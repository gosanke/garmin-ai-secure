#!/usr/bin/env python3
"""
sync_garmin.py -- read-only Garmin Connect -> local files sync.

Security posture:
  - No network calls except Garmin's own API (via the garminconnect library).
  - Credentials: entered once, interactively, hidden prompt. Never stored,
    never in env vars or shell history, never printed.
  - Token: saved by the library to a private directory (chmod 700/600 on
    Mac/Linux), never printed. Lasts about a year.
  - All strings coming back from the API are sanitized before they are used
    in filenames or written into notes.

Usage:
  python sync_garmin.py --login             one-time interactive login (email/password/2FA)
  python sync_garmin.py --days 3 --dry-run  print what would be written
  python sync_garmin.py --days 3            write markdown notes + data.json

(Windows: use "py" or "python". macOS/Linux: "python3".)

Output layout (under --out, default ./garmin next to this script):
  daily/YYYY-MM-DD.md          one wellness note per day
  activities/YYYY-MM-DD-<type>-<id>.md   (with splits + HR zones, v2)
  physio.md                    current physiology snapshot (VO2max, training
                               status, race predictions), refreshed each run
  data.json                    merged raw store, updated each run

v2 additions: physiology snapshot, per-activity splits and HR-in-zones,
menstrual cycle data (rendered only when your account has it). Use --light
to skip the per-activity detail calls (2 extra API calls per workout).

NOTE: the output is your health data in plain text. If you point --out at a
cloud-synced folder (Dropbox, OneDrive, iCloud), it will be uploaded there.
That may be exactly what you want -- just know it.
"""

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path

try:
    from garminconnect import (
        Garmin,
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
        GarminConnectTooManyRequestsError,
    )
except ImportError:
    sys.exit("garminconnect is not installed. Run: pip install -r requirements.txt")

__version__ = "3.0"

DEFAULT_TOKEN_DIR = Path.home() / ".garminconnect"
# Output location resolves in one place regardless of how the script is invoked:
# GARMIN_OUT_DIR env var if set (see ~/.bashrc), else ./garmin next to this script.
# The scheduled runner (run_sync.sh) still passes --out explicitly, so this default
# only governs manual/argless runs — it exists to stop those writing a shadow copy.
DEFAULT_OUT_DIR = (
    Path(os.environ["GARMIN_OUT_DIR"])
    if os.environ.get("GARMIN_OUT_DIR")
    else Path(__file__).resolve().parent / "garmin"
)
MAX_DAYS = 1000  # ceiling for manual/backfill pulls only; routine task still uses --days 3.
                 # Raised from 90 (2026-08-17) so deep history (2025+) can be backfilled;
                 # the 90-day cap was our own constant, not a Garmin limit.
CMD = "py sync_garmin.py" if os.name == "nt" else "python3 sync_garmin.py"
STATUS_FILE = "LAST_RUN_STATUS.txt"

# Console output should never crash on exotic codepages (Task Scheduler logs etc.)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")


# ----------------------------------------------------------------------
# sanitizers -- everything from the API is untrusted
# ----------------------------------------------------------------------

def clean_text(value, limit=100):
    """Strip control characters and newlines, cap length. For display/notes."""
    if value is None:
        return None
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()
    return (s[:limit] + "...") if len(s) > limit else s


def fs_name(value, limit=40):
    """Reduce a string to a safe filename component (allowlist)."""
    s = re.sub(r"[^A-Za-z0-9_-]", "_", str(value or ""))
    return s[:limit] or "unknown"


def valid_day(value):
    """Return YYYY-MM-DD if it looks like one, else 'unknown-date'."""
    s = str(value or "")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else "unknown-date"


def contained_path(base: Path, *parts) -> Path:
    """Join parts under base and refuse anything that escapes base."""
    p = base.joinpath(*parts).resolve()
    if not p.is_relative_to(base.resolve()):
        raise ValueError("path escape blocked")
    return p


def restrict_perms(path: Path) -> None:
    """chmod 700 (dir) / 600 (file). No-op where unsupported (Windows ACLs)."""
    try:
        os.chmod(path, 0o700 if path.is_dir() else 0o600)
    except OSError:
        pass


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def safe(fn, *args):
    """Call an API function; tolerate per-endpoint failures, but STOP the whole
    run on auth/rate-limit problems so we never overwrite good notes with n/a."""
    try:
        return fn(*args)
    except (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError) as exc:
        sys.exit(
            f"Stopping: {type(exc).__name__}.\n"
            f"Either the saved token expired (run: {CMD} --login) "
            "or Garmin is rate-limiting (wait an hour and try again)."
        )
    except Exception as exc:  # noqa: BLE001 -- one bad endpoint becomes a gap, not a crash
        # Include the message, not just the type: "GarminConnectConnectionError"
        # alone tells you nothing about which endpoint died or why. Passed
        # through clean_text so a multi-line or over-long library message can
        # not wreck the run output.
        print(f"    (skipped {fn.__name__}: {type(exc).__name__}: {clean_text(exc, 160)})")
        return None


def dig(obj, *keys, default=None):
    """Nested .get() that tolerates None and missing keys."""
    for key in keys:
        if obj is None:
            return default
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list) and isinstance(key, int) and len(obj) > key:
            obj = obj[key]
        else:
            return default
    return obj if obj is not None else default


def fmt(value, suffix="", divisor=1, digits=None):
    if value is None:
        return "n/a"
    value = value / divisor
    if digits is not None:
        value = round(value, digits)
        if digits == 0:
            value = int(value)
    return f"{value}{suffix}"


def hms(seconds):
    if seconds is None:
        return "n/a"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}:{m:02d} h" if h else f"{m} min"


def race_time(seconds):
    """Seconds -> h:mm:ss or mm:ss, for race predictions and splits."""
    if seconds is None:
        return "n/a"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ----------------------------------------------------------------------
# auth
# ----------------------------------------------------------------------

def do_login(token_dir: Path) -> None:
    if not sys.stdin.isatty():
        sys.exit(
            "Run --login from a real terminal (Terminal on macOS, "
            "PowerShell or cmd on Windows) -- not an IDE, Git Bash, or a pipe. "
            "Your password cannot be hidden here."
        )
    print("Garmin Connect one-time login (credentials are not stored, not echoed).")
    email = input("Garmin email: ").strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Garmin password (hidden): ")
        except getpass.GetPassWarning:
            sys.exit("This terminal cannot hide your password. Use PowerShell/Terminal instead.")

    def prompt_mfa():
        return input("2FA code from Garmin (if asked): ").strip()

    api = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)
    token_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    restrict_perms(token_dir)
    try:
        # The library persists tokens to this path itself (garminconnect >= 0.2.28).
        api.login(str(token_dir))
    except Exception as exc:  # noqa: BLE001 -- never dump tracebacks near a password prompt
        sys.exit(f"Login failed ({type(exc).__name__}). Check email, password and 2FA code.")
    for f in token_dir.iterdir():
        restrict_perms(f)
    print(f"Login OK. Token saved to {token_dir} (keep this directory private).")
    print("You will not need your password again until the token expires (~1 year).")


def resume(token_dir: Path) -> Garmin:
    api = Garmin()
    api.login(str(token_dir))
    return api


# ----------------------------------------------------------------------
# pulls
# ----------------------------------------------------------------------

def pull_wellness(api: Garmin, day: str) -> dict:
    summary = safe(api.get_user_summary, day)
    sleep = safe(api.get_sleep_data, day)
    hrv = safe(api.get_hrv_data, day)
    readiness = safe(api.get_training_readiness, day)

    return {
        "date": day,
        "resting_hr": dig(summary, "restingHeartRate"),
        "steps": dig(summary, "totalSteps"),
        "stress_avg": dig(summary, "averageStressLevel"),
        "body_battery_low": dig(summary, "bodyBatteryLowestValue"),
        "body_battery_high": dig(summary, "bodyBatteryHighestValue"),
        "active_kcal": dig(summary, "activeKilocalories"),
        "sleep_seconds": dig(sleep, "dailySleepDTO", "sleepTimeSeconds"),
        "sleep_score": dig(sleep, "dailySleepDTO", "sleepScores", "overall", "value"),
        "hrv_last_night": dig(hrv, "hrvSummary", "lastNightAvg"),
        "hrv_status": clean_text(dig(hrv, "hrvSummary", "status"), 30),
        "training_readiness": dig(readiness, 0, "score"),
        "training_readiness_level": clean_text(dig(readiness, 0, "level"), 30),
    }


def has_data(w: dict) -> bool:
    return any(v is not None for k, v in w.items() if k != "date")


def pull_activities(api: Garmin, start: str, end: str) -> list:
    acts = safe(api.get_activities_by_date, start, end) or []
    out = []
    for a in acts:
        item = {
            "id": dig(a, "activityId"),
            "name": clean_text(dig(a, "activityName")),
            "type": clean_text(dig(a, "activityType", "typeKey"), 40),
            "start_local": clean_text(dig(a, "startTimeLocal"), 30),
            "distance_m": dig(a, "distance"),
            "duration_s": dig(a, "duration"),
            "avg_hr": dig(a, "averageHR"),
            "max_hr": dig(a, "maxHR"),
            "elev_gain_m": dig(a, "elevationGain"),
            "calories": dig(a, "calories"),
        }
        if item["id"] is None:
            # stable fallback key so two id-less activities never collide
            seed = f"{item['name']}|{item['start_local']}".encode("utf-8")
            item["id"] = "x" + hashlib.sha1(seed).hexdigest()[:10]
        out.append(item)
    return out


def pull_activity_depth(api: Garmin, act_id) -> dict:
    """Splits + HR-in-zones for one activity (2 API calls). v2."""
    depth = {"splits": [], "hr_zones": []}
    laps = safe(api.get_activity_splits, act_id)
    for lap in (dig(laps, "lapDTOs") or [])[:30]:
        depth["splits"].append({
            "distance_m": dig(lap, "distance"),
            "duration_s": dig(lap, "duration"),
            "avg_hr": dig(lap, "averageHR"),
            "elev_gain_m": dig(lap, "elevationGain"),
        })
    zones = safe(api.get_activity_hr_in_timezones, act_id) or []
    for z in zones[:8]:
        depth["hr_zones"].append({
            "zone": dig(z, "zoneNumber"),
            "secs": dig(z, "secsInZone"),
        })
    return depth


def pull_physio(api: Garmin) -> dict:
    """Current physiology snapshot: VO2max, training status, race predictions. v2."""
    today = date.today().isoformat()
    ts = safe(api.get_training_status, today)
    rp = safe(api.get_race_predictions)

    status = acwr = load_chronic = None
    lts = dig(ts, "mostRecentTrainingStatus", "latestTrainingStatusData")
    if isinstance(lts, dict) and lts:
        first = next(iter(lts.values()), None)
        status = clean_text(dig(first, "trainingStatusFeedbackPhrase"), 40)
        acwr = dig(first, "acuteTrainingLoadDTO", "dailyAcuteChronicWorkloadRatio")
        load_chronic = dig(first, "acuteTrainingLoadDTO", "dailyTrainingLoadChronic")

    return {
        "date": today,
        "vo2max": dig(ts, "mostRecentVO2Max", "generic", "vo2MaxPreciseValue",
                      default=dig(ts, "mostRecentVO2Max", "generic", "vo2MaxValue")),
        "training_status": status,
        "acwr": acwr,
        "load_chronic": load_chronic,
        "pred_5k_s": dig(rp, "time5K"),
        "pred_10k_s": dig(rp, "time10K"),
        "pred_half_s": dig(rp, "timeHalfMarathon"),
        "pred_marathon_s": dig(rp, "timeMarathon"),
    }


def pull_cycle(api: Garmin, day: str) -> dict | None:
    """Menstrual cycle data for one day, when the account tracks it. v2.
    Returns None quietly for accounts without cycle tracking."""
    raw = safe(api.get_menstrual_data_for_date, day)
    if not raw or not isinstance(raw, dict):
        return None
    day_in_cycle = dig(raw, "dayInCycle")
    phase = clean_text(
        dig(raw, "phase", default=dig(raw, "phaseType", default=dig(raw, "currentPhase"))),
        30,
    )
    if day_in_cycle is None and phase is None:
        return None
    return {"day_in_cycle": day_in_cycle, "phase": phase}


# ----------------------------------------------------------------------
# rendering (all untrusted strings pass clean_text; names go in code spans)
# ----------------------------------------------------------------------

def yaml_frontmatter(fields: dict) -> list[str]:
    """
    Emit YAML frontmatter so Obsidian Dataview/Bases can index the series.

    Two deliberate rules:
      - raw values only, never derived ones, so a changed definition later does
        not require rewriting history (compute in the query instead)
      - None is omitted rather than written as an empty key, which would
        otherwise put a null in every query result
    """
    lines = ["---"]
    for key, val in fields.items():
        if val is None:
            continue
        if isinstance(val, str):
            text = clean_text(val)
            # Quote only when the value would otherwise change meaning in YAML.
            # Leaving plain values bare matters: bare 2026-08-13 parses as a
            # real date, which Dataview can sort and filter on, whereas the
            # quoted form is just a string.
            if text == "" or not re.fullmatch(r"[A-Za-z0-9_./-]+", text) \
                    or text.lower() in {"true", "false", "null", "yes", "no", "on", "off"}:
                text = '"' + text.replace('"', '\\"') + '"'
            lines.append(f"{key}: {text}")
        else:
            lines.append(f"{key}: {val}")
    lines.append("---")
    lines.append("")
    return lines


def render_daily(w: dict, cycle: dict | None = None) -> str:
    fm = {
        "date": w["date"],
        "type": "garmin-daily",
        "resting_hr": w["resting_hr"],
        "hrv_last_night": w["hrv_last_night"],
        "hrv_status": w["hrv_status"],
        "sleep_seconds": w["sleep_seconds"],
        "sleep_score": w["sleep_score"],
        "body_battery_low": w["body_battery_low"],
        "body_battery_high": w["body_battery_high"],
        "stress_avg": w["stress_avg"],
        "steps": w["steps"],
        "active_kcal": w["active_kcal"],
        "training_readiness": w["training_readiness"],
    }
    if cycle:
        fm["cycle_day"] = cycle["day_in_cycle"]
        fm["cycle_phase"] = cycle["phase"]

    lines = yaml_frontmatter(fm) + [
        f"# Garmin wellness {w['date']}",
        "",
        f"- Resting HR: {fmt(w['resting_hr'], ' bpm')}",
        f"- HRV (overnight): {fmt(w['hrv_last_night'], ' ms')} ({w['hrv_status'] or 'n/a'})",
        f"- Sleep: {hms(w['sleep_seconds'])} (score {fmt(w['sleep_score'])})",
        f"- Body battery: {fmt(w['body_battery_low'])} -> {fmt(w['body_battery_high'])}",
        f"- Stress (avg): {fmt(w['stress_avg'])}",
        f"- Steps: {fmt(w['steps'])}",
        f"- Training readiness: {fmt(w['training_readiness'])} ({w['training_readiness_level'] or 'n/a'})",
        f"- Active kcal: {fmt(w['active_kcal'])}",
    ]
    if cycle:
        lines.append(
            f"- Cycle: day {fmt(cycle['day_in_cycle'])}"
            + (f" ({cycle['phase']})" if cycle["phase"] else "")
        )
    lines.append("")
    return "\n".join(lines)


def render_physio(ph: dict) -> str:
    preds = " | ".join([
        f"5K {race_time(ph['pred_5k_s'])}",
        f"10K {race_time(ph['pred_10k_s'])}",
        f"Half {race_time(ph['pred_half_s'])}",
        f"Marathon {race_time(ph['pred_marathon_s'])}",
    ])
    fm = {
        "date": ph["date"],
        "type": "garmin-physio",
        "vo2max": ph["vo2max"],
        "training_status": ph["training_status"],
        "acwr": ph["acwr"],
        "load_chronic": ph["load_chronic"],
        "pred_5k_s": ph["pred_5k_s"],
        "pred_10k_s": ph["pred_10k_s"],
        "pred_half_s": ph["pred_half_s"],
        "pred_marathon_s": ph["pred_marathon_s"],
    }
    return "\n".join(yaml_frontmatter(fm) + [
        f"# Garmin physiology snapshot {ph['date']}",
        "",
        f"- VO2max: {fmt(ph['vo2max'])}",
        f"- Training status: {ph['training_status'] or 'n/a'}",
        f"- Acute:chronic load ratio: {fmt(ph['acwr'], digits=2)} (chronic load {fmt(ph['load_chronic'], digits=0)})",
        f"- Race predictions: {preds}",
        "",
        "(Predictions assume a flat course; trail/mountain races run slower.)",
        "",
    ])


def render_activity(a: dict, day: str, depth: dict | None = None) -> str:
    pace = ""
    if a["distance_m"] and a["duration_s"] and a["distance_m"] > 0:
        sec_per_km = a["duration_s"] / (a["distance_m"] / 1000)
        pace = f"\n- Pace: {int(sec_per_km // 60)}:{int(sec_per_km % 60):02d} /km"

    # Prefer the freshly-pulled depth, but fall back to what is already stored
    # so a re-render from data.json keeps the zone fields.
    zones = (depth or {}).get("hr_zones") or a.get("hr_zones") or []
    splits = (depth or {}).get("splits") or a.get("splits") or []

    fm = {
        "date": day,
        "type": "garmin-activity",
        "activity_type": a["type"],
        "activity_id": a["id"],
        "name": a["name"],
        "start_local": a["start_local"],
        "distance_m": a["distance_m"],
        "duration_s": a["duration_s"],
        "avg_hr": a["avg_hr"],
        "max_hr": a["max_hr"],
        "elev_gain_m": a["elev_gain_m"],
        "calories": a["calories"],
    }
    # Seconds-in-zone as their own fields: this is the raw API value, and it is
    # what makes "how much of this week was actually easy" a one-line query.
    for z in zones:
        if z.get("zone") is not None and z.get("secs") is not None:
            fm[f"hr_z{int(z['zone'])}_s"] = int(z["secs"])

    lines = yaml_frontmatter(fm) + [
        f"# Garmin activity {day} ({a['type'] or 'unknown'})",
        "",
        f"- Name: `{(a['name'] or 'Activity').replace('`', '')}`",
        f"- Start: {a['start_local'] or 'n/a'}",
        f"- Distance: {fmt(a['distance_m'], ' km', divisor=1000, digits=2)}",
        f"- Duration: {hms(a['duration_s'])}" + pace,
        f"- Avg HR: {fmt(a['avg_hr'], ' bpm', digits=0)} (max {fmt(a['max_hr'], '', digits=0)})",
        f"- Elevation gain: {fmt(a['elev_gain_m'], ' m', digits=0)}",
        f"- Calories: {fmt(a['calories'], '', digits=0)}",
    ]
    if zones:
        parts = [
            f"Z{z['zone']} {int((z['secs'] or 0) / 60)}m"
            for z in sorted(zones, key=lambda z: z["zone"] or 0)
            if z["zone"] is not None
        ]
        if parts:
            lines.append(f"- HR zones: {' | '.join(parts)}")
    if splits:
        lines += ["", "## Splits", ""]
        for i, lap in enumerate(splits, 1):
            lines.append(
                f"- {i}: {fmt(lap['distance_m'], ' km', divisor=1000, digits=2)}"
                f"  {race_time(lap['duration_s'])}"
                f"  avg HR {fmt(lap['avg_hr'], '', digits=0)}"
                f"  +{fmt(lap['elev_gain_m'], 'm', digits=0)}"
            )
    lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------

def load_store(store_path: Path) -> dict:
    fresh = {"wellness": {}, "activities": {}, "last_sync": None}
    if not store_path.exists():
        return fresh
    try:
        store = json.loads(store_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        print("  (existing data.json unreadable -- starting fresh)")
        return fresh
    if (
        not isinstance(store, dict)
        or not isinstance(store.get("wellness"), dict)
        or not isinstance(store.get("activities"), dict)
    ):
        print("  (existing data.json has unexpected shape -- starting fresh)")
        return fresh
    return store


def write_status(out_dir: Path, verdict: str, detail: str = "") -> None:
    """
    Record the runner's OWN verdict of the run.

    A scheduled job's exit code answers "did the process end cleanly", never
    "did the job do its work". This one's most common real failure -- the watch
    has not offloaded yet, so the pull returns nothing -- ends cleanly and would
    otherwise show green forever. A health check should read this file, and
    should treat a status older than ~24h as STALE: a PASS left behind by a job
    that has stopped running is not a pass.

    Verdicts: PASS (newest day had data) | NO_DATA (ran fine, nothing to fetch)
              | FAIL (aborted).
    """
    try:
        path = out_dir / STATUS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        line = f"{verdict} {stamp} v{__version__}"
        path.write_text(f"{line}\n{detail}\n" if detail else f"{line}\n",
                        encoding="utf-8")
    except OSError as exc:
        # Never let status bookkeeping take down a run that otherwise worked.
        print(f"  (could not write {STATUS_FILE}: {type(exc).__name__})")


def run_sync(api: Garmin, days: int, out_dir: Path, dry_run: bool, light: bool) -> None:
    today = date.today()
    day_list = [(today - timedelta(days=i)).isoformat() for i in range(days)]
    start, end = day_list[-1], day_list[0]

    store_path = out_dir / "data.json"
    store = load_store(store_path)

    days_written = 0
    acts_written = 0
    newest_had_data = False

    print(f"Pulling wellness for {days} day(s): {start} .. {end}")
    for day in day_list:
        print(f"  {day}")
        w = pull_wellness(api, day)
        cycle = pull_cycle(api, day)
        if cycle:
            store.setdefault("menstrual", {})[day] = cycle
        if not has_data(w):
            print("    (no data for this day -- skipped, existing note kept)")
            continue
        if day == day_list[0]:
            newest_had_data = True
        days_written += 1
        store["wellness"][day] = w
        note = render_daily(w, cycle)
        if dry_run:
            print(note)
        else:
            path = contained_path(out_dir, "daily", f"{day}.md")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note, encoding="utf-8")

    print("Pulling physiology snapshot...")
    ph = pull_physio(api)
    if any(v is not None for k, v in ph.items() if k != "date"):
        store.setdefault("physio", {})[ph["date"]] = ph
        note = render_physio(ph)
        if dry_run:
            print(note)
        else:
            # physio.md keeps the newest snapshot (unchanged behaviour), but the
            # series is the interesting part -- VO2max, training status and load
            # only mean anything as a trend. Writing one dated note per snapshot
            # makes that queryable instead of stranding it inside data.json.
            path = contained_path(out_dir, "physio.md")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note, encoding="utf-8")
            dated = contained_path(out_dir, "physio", f"{ph['date']}.md")
            dated.parent.mkdir(parents=True, exist_ok=True)
            dated.write_text(note, encoding="utf-8")
    else:
        print("  (no physiology data -- skipped)")

    print("Pulling activities...")
    for a in pull_activities(api, start, end):
        day = valid_day(a["start_local"])
        print(f"  {day}  {a['type'] or '?'}  {a['name'] or ''}")
        depth = None
        if not light:
            depth = pull_activity_depth(api, a["id"])
            a["splits"] = depth["splits"]
            a["hr_zones"] = depth["hr_zones"]
        else:
            # A light pull carries no splits/zones. Carry forward whatever a
            # previous full pull stored, because the assignment below REPLACES
            # the entry -- without this, one convenience backfill silently
            # strips depth from every activity it touches. That is exactly what
            # happened on 2026-08-14 and cost a full set of splits and zones.
            prev = store["activities"].get(str(a["id"])) or {}
            for key in ("splits", "hr_zones"):
                if prev.get(key):
                    a[key] = prev[key]
        store["activities"][str(a["id"])] = a
        note = render_activity(a, day, depth)
        if dry_run:
            print(note)
        else:
            fname = f"{day}-{fs_name(a['type'])}-{fs_name(a['id'], 20)}.md"
            try:
                path = contained_path(out_dir, "activities", fname)
            except ValueError:
                print("    (unsafe filename blocked)")
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note, encoding="utf-8")
            acts_written += 1

    if not dry_run:
        store["last_sync"] = datetime.now().isoformat(timespec="seconds")
        store_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.write_text(
            json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        # The newest day is the one that matters: if it came back empty the run
        # succeeded but achieved nothing, which usually means the watch has not
        # synced to Garmin Connect yet. That is a legitimate outcome, so the
        # exit code stays 0 -- but it must not read as PASS.
        verdict = "PASS" if newest_had_data else "NO_DATA"
        detail = (f"days={days_written}/{days} activities={acts_written} "
                  f"newest={day_list[0]}")
        if not newest_had_data:
            # Distinguish two NO_DATA causes so the alert can say the right thing:
            #  - offload_lag: the watch has NOT uploaded to Garmin for the missing
            #    day yet -> "open Garmin Connect to force a sync" (actionable).
            #  - empty_synced: the watch DID upload on/after the missing day, yet
            #    Garmin has nothing for it -> genuinely no data (not worn / rest);
            #    forcing a sync would achieve nothing.
            reason = "offload_lag"
            upinfo = ""
            try:
                dlu = api.get_device_last_used() or {}
                up_ms = dlu.get("lastUsedDeviceUploadTime")
                if up_ms:
                    up_date = datetime.fromtimestamp(up_ms / 1000).date().isoformat()
                    upinfo = f" lastupload={up_date}"
                    if up_date >= day_list[0]:
                        reason = "empty_synced"
            except Exception:
                pass  # any failure -> keep the actionable default
            detail += f"  reason={reason}{upinfo}  (no data for the newest day)"
        write_status(out_dir, verdict, detail)
        print(f"Done ({verdict}). Output in {out_dir}")
    else:
        print("Dry run -- nothing written.")


def main() -> None:
    p = argparse.ArgumentParser(description="Read-only Garmin Connect -> local files sync.")
    p.add_argument("--login", action="store_true", help="one-time interactive login")
    p.add_argument("--days", type=int, default=3, help=f"days back to pull (1-{MAX_DAYS}, default 3)")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="output directory")
    p.add_argument("--tokens", type=Path, default=DEFAULT_TOKEN_DIR, help="token directory")
    p.add_argument("--dry-run", action="store_true", help="print instead of writing files")
    p.add_argument("--light", action="store_true",
                   help="skip per-activity splits/HR-zone calls (2 per workout). "
                        "Never downgrades depth already stored.")
    p.add_argument("--version", action="version",
                   version=f"sync_garmin.py {__version__}")
    args = p.parse_args()

    if args.login:
        do_login(args.tokens)
        return

    days = max(1, min(args.days, MAX_DAYS))
    if days != args.days:
        print(f"--days limited to {days} (protects against rate-limiting).")

    try:
        api = resume(args.tokens)
    except GarminConnectAuthenticationError:
        sys.exit(f"No valid saved token in {args.tokens}.\nRun: {CMD} --login")
    except (GarminConnectConnectionError, OSError) as exc:
        sys.exit(
            f"Could not reach Garmin ({type(exc).__name__}). This looks like a "
            "network problem, NOT a login problem -- do not re-enter your "
            "password. Try again later."
        )
    except Exception as exc:  # noqa: BLE001
        sys.exit(
            f"Unexpected error during token login ({type(exc).__name__}).\n"
            f"If this persists, run: {CMD} --login"
        )

    try:
        run_sync(api, days, args.out, args.dry_run, args.light)
    except SystemExit as exc:
        # safe() aborts mid-run via sys.exit on auth expiry or rate-limiting.
        # Record that before the process leaves, otherwise the status file keeps
        # showing the last PASS while the job has actually been failing for days.
        if not args.dry_run and exc.code not in (0, None):
            write_status(args.out, "FAIL", clean_text(exc.code, 200) or "aborted")
        raise
    except Exception as exc:  # noqa: BLE001 -- record, then re-raise unchanged
        if not args.dry_run:
            write_status(args.out, "FAIL",
                         f"{type(exc).__name__}: {clean_text(exc, 200)}")
        raise


if __name__ == "__main__":
    main()
