# Garmin → AI, the secure way (Windows + Mac)

## ⚠️ If you are upgrading from v2, read this first

**v2's `--light` flag silently destroyed data.** When run over an existing
store it overwrote each activity with a summary-only copy, stripping the
splits and HR-zone time a previous full run had saved. It replaced entries
instead of merging them.

**Fixed in v3** — a light run can no longer downgrade stored detail. But the
fix does not bring back what was already lost. If you ever ran `--light`,
re-pull once without it:

```
Windows:  py sync_garmin.py --days 90
Mac:      python3 sync_garmin.py --days 90
```

## What's new in v3 — and why

- **Obsidian-ready notes.** Every note now opens with YAML frontmatter —
  `resting_hr`, `hrv_last_night`, `sleep_seconds`, `distance_m`, `avg_hr`,
  `hr_z1_s`…`hr_z5_s` and the rest — so Dataview and Bases can query your
  training as a table instead of you scrolling a folder. *Why:* markdown that
  a human reads is nice; markdown a query engine reads is a dashboard. Raw
  values only, no derived fields, so you can change a definition later without
  rewriting history.
- **The run tells you whether it worked.** Each run writes
  `LAST_RUN_STATUS.txt` with `PASS`, `NO_DATA` or `FAIL`. *Why:* the most
  common real failure — your watch hasn't synced to Garmin Connect yet — ends
  cleanly and returns nothing, so a scheduled task reports success and you
  never find out. An exit code answers "did the process finish", never "did
  the job do its work". Point any health check at this file, and treat a
  status older than 24h as stale: a `PASS` left behind by a job that stopped
  running is not a pass.
- **Physiology as a series, not a snapshot.** `physio/YYYY-MM-DD.md` per
  reading, alongside the existing `physio.md`. *Why:* VO2max and training
  status mean nothing as a single number and everything as a trend — and the
  series was previously trapped inside `data.json` where nothing could read it.
- Plus: `--version`, and skipped-endpoint messages now say *why* they failed
  rather than only naming the exception type.

## What's new in v2 — and why

v1 pulled recovery data (sleep, HRV, resting HR, body battery, stress).
v2 adds three things, chosen deliberately rather than dumping every endpoint
Garmin has:

- **Physiology snapshot** (`physio.md`, refreshed every run): VO2max,
  training status (Productive / Maintaining / Detraining…), acute:chronic
  training load ratio, and Garmin's race predictions. *Why:* this is your
  objective fitness trend. Your AI coach can now answer "am I actually
  getting fitter?" with a number instead of a feeling — and the race
  predictions make a free monthly progress check.
- **Splits and HR-zone time per workout**, inside each activity note.
  *Why:* "45 min run, avg HR 148" hides everything that matters. Splits +
  zone distribution let your coach see whether your easy run was actually
  easy, and how you faded (or didn't) over the session.
- **Menstrual cycle data** — cycle day and phase appear in your daily note
  *if* your Garmin account tracks it (invisible otherwise). *Why:* for
  female athletes the cycle phase measurably affects training load
  tolerance, sleep, and HRV. An AI coach that sees "day 24" next to a poor
  HRV reading gives better advice than one guessing in the dark. **Privacy
  note:** this is extra-sensitive health data written as plain text — read
  the cloud-folder warning below and decide consciously where these files
  live.

Design choices, so you know what we did NOT do: no golf scorecards, no
badges, no social features — only data an endurance coach acts on. And a new
`--light` flag skips the per-workout detail calls (2 extra API requests per
workout) if you want the minimal footprint. Everything still runs under the
same security posture as v1 — read-only, local-only, reviewed.

---

Pull your own Garmin data — workouts plus the recovery and physiology numbers
Strava can't give you (sleep, HRV, resting HR, body battery, stress, VO2max,
training load) — into a plain folder of markdown notes your AI coach can read.

This is a small, audited, **read-only** script. It was security-reviewed
before sharing. What that means in practice:

- **Your password is typed once**, into a hidden prompt, and never stored —
  not in files, not in environment variables, not in your shell history.
- **The login token** (valid ~1 year) is saved to a private folder
  (`~/.garminconnect`) with restricted permissions and is **never printed**.
- **The only network connection is to Garmin.** There is no upload endpoint,
  no analytics, no cloud anything. You can read the script and check.
- **Dependencies are pinned to exact versions** so a compromised future
  release of a library can't slip in during install.
- Everything Garmin returns is sanitized before it touches a filename or a
  note.

## Setup (5 minutes, once)

**1. Install Python 3.10+** (skip if you have it)
- Windows: https://www.python.org/downloads/ — tick **"Add python.exe to PATH"**
- Mac: `python3 --version` in Terminal — macOS usually has it already

**2. Put this folder somewhere permanent**, open a terminal *in that folder*:
- Windows: File Explorer → right-click in the folder → "Open in Terminal"
- Mac: Terminal → type `cd `, drag the folder onto the window, press Enter

**3. Install the library** (exact name: `garminconnect` — beware lookalikes):

```
Windows:  py -m pip install -r requirements.txt
Mac:      python3 -m pip install -r requirements.txt
```

**4. Log in once** (the only time you type your Garmin password — use a real
terminal, not an IDE or Git Bash; the script refuses to run where your
password can't be hidden):

```
Windows:  py sync_garmin.py --login
Mac:      python3 sync_garmin.py --login
```

**5. Test:**

```
Windows:  py sync_garmin.py --days 3 --dry-run
Mac:      python3 sync_garmin.py --days 3 --dry-run
```

You should see your last 3 days print out. Drop `--dry-run` to write the
files for real. Then point your AI coach at the `garmin/` folder.

## What you get

```
garmin/
  daily/2026-07-03.md       one wellness note per day (+ cycle day/phase if tracked)
  activities/…              one note per workout, with splits + HR zones
  physio/2026-07-03.md      one note per physiology reading — the trend
  physio.md                 the newest reading, refreshed each run
  data.json                 the full store, updated each run
  LAST_RUN_STATUS.txt       PASS / NO_DATA / FAIL + timestamp
```

Every note carries YAML frontmatter, so in Obsidian you can go straight to
querying rather than reading:

````
```dataview
TABLE distance_m / 1000 AS "km", avg_hr, elev_gain_m
FROM "garmin/activities"
WHERE activity_type = "trail_running"
SORT date DESC
```
````

Add `--light` to any sync command to skip the per-workout splits/HR-zone
calls (fewer API requests, summary-only activity notes). Since v3 it will
never overwrite detail a full run already stored.

## Run it automatically every morning

**Pick the time carefully.** Earlier releases of this README suggested 06:30,
which turns out to be a trap: your watch usually hasn't uploaded the night's
sleep and HRV to Garmin Connect that early, so the run fetches nothing,
exits cleanly, and your scheduler reports success. **Schedule it for around
08:30**, after your watch has had a chance to sync — and check
`LAST_RUN_STATUS.txt` says `PASS` rather than `NO_DATA` the first few
mornings. Keeping `--days 3` means an occasional missed morning is picked up
by the next run anyway.

**Windows — Task Scheduler:** Start menu → "Task Scheduler" → Create Basic
Task → Daily, 08:30 → Start a program:
- Program: `py`
- Arguments: `sync_garmin.py --days 3`
- Start in: the full path of this folder

Then open the task's Properties → Settings → tick **"Run task as soon as
possible after a scheduled start is missed"** (so it catches up when your
machine was off).

**Mac — cron:** in Terminal, `crontab -e`, add one line (adjust the path):

```
30 8 * * * cd /path/to/this/folder && /usr/bin/python3 sync_garmin.py --days 3
```

Your computer must be awake for scheduled runs; the Windows catch-up setting
handles mornings when it wasn't.

**Don't judge the job by its exit code.** It exits 0 when there was simply
nothing new to fetch, which is correct behaviour but indistinguishable from
success. Read `LAST_RUN_STATUS.txt` instead — and treat a file older than a
day as a failure regardless of what it says inside.

## Good to know

- **Your health data is written as plain text files.** If this folder lives
  in Dropbox/OneDrive/iCloud, the notes sync to that cloud. Fine if intended
  — just be aware. This matters double in v2 if your account tracks
  menstrual data: cycle day and phase are written into the daily notes.
- **Keep `~/.garminconnect` private.** It's a login credential. Never post
  it, never commit it to git, never paste it into a chat.
- **Token expired (~1 year) or password changed?** Run `--login` again.
  The script tells you clearly when that's needed — and it also tells you
  when a failure is just a network problem, so you never re-enter your
  password for no reason.
- **Garmin changed something and it broke?** Update the library and retry:
  `py -m pip install -U garminconnect` (then re-run `--login` if asked).
  Note that updating moves you off the pinned version — check the project's
  changelog if you're cautious.
- This uses Garmin's unofficial login flow via the open-source
  [python-garminconnect](https://github.com/cyberjunky/python-garminconnect)
  library — Garmin has no public consumer API. Rare but possible: Garmin
  may prompt you to re-verify your account.

## Privacy summary

| | |
|---|---|
| Reads from Garmin | activities + daily wellness |
| Writes to Garmin | **nothing** (read-only) |
| Sends anywhere else | **nothing** |
| Stores your password | **no** |
| Stores a login token | yes — locally, permission-restricted, ~1 year |
