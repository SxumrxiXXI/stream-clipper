#!/usr/bin/env python3
"""The whole pipeline, once a day.

    .venv/bin/python src/daily.py            # run it now
    .venv/bin/python src/daily.py --no-discover   # skip the hunt for new streamers
    .venv/bin/python src/daily.py --round         # a short round between daily runs

1. Discover: which categories and streamers are hot on Twitch right now. New
   names land on the automatic watchlist as `watching` (never clipped until you
   mark them approved in config/streamers.yaml).
2. Scan + make: rank the best moments of every streamer on the watchlist and
   turn the top ones from APPROVED streamers into clips, with captions and
   hashtags, added to the posting queue.
3. Plan: give the new clips their time slots.
4. Send: schedule them on the platforms, only if auto_post is true in
   config/posting.yaml. Otherwise it stops here and tells you what is waiting.
5. Stats: pull views for what was posted earlier.
6. Clean up: delete clip folders that are posted and live, and old working
   files (src/cleanup.py).

A round (--round) is the short version for busy weeks: it looks only at the
last few hours, makes one clip, and puts it in the next posting slot in place
of the older clip that held it. Rounds run only between `rounds_start` and
`rounds_until` in config/posting.yaml.

Everything is logged to data/logs/daily-<date>.log.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
sys.path.insert(0, str(ROOT / "src"))
import progress  # noqa: E402


QUIET = False      # --quiet: details go to the log file only (the console may be public)


def step(log, title: str, cmd: list[str]) -> int:
    started = dt.datetime.now()
    line = f"\n===== {title} ({started:%H:%M:%S}) ====="
    print(line, flush=True)
    log.write(line + "\n")
    log.flush()
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for out in p.stdout:
        log.write(out)
        if not QUIET and "it/s]" not in out:
            print(out, end="", flush=True)
    rc = p.wait()
    took = f"      took {(dt.datetime.now() - started).total_seconds() / 60:.1f} min, exit {rc}"
    log.write(took + "\n")
    if QUIET:
        print(took, flush=True)
    return rc


def run_round(a, cfg: dict, log_path: Path) -> None:
    """One short round: the freshest good moment of the last hours, into the next slot."""
    now = dt.datetime.now()
    today = os.environ.get("CLIP_PRETEND_DATE") or dt.date.today().isoformat()
    start, until = str(cfg.get("rounds_start") or ""), str(cfg.get("rounds_until") or "")
    if not a.force and not (start and start <= today <= (until or start)):
        print(f"rounds are not switched on for {today} (rounds_start / rounds_until in config/posting.yaml)")
        sys.exit(0)
    # GitHub's timer and the backup on the owner's machine may both start a round:
    # the second one finds the first one's clean finish and stops.
    done = re.findall(r"^round finished (\S+)$", log_path.read_text(), re.M) if log_path.exists() else []
    if done and not a.force and now - dt.datetime.fromisoformat(done[-1]) < dt.timedelta(minutes=150):
        print(f"a round already finished at {done[-1][11:]}; not running another so soon")
        sys.exit(0)
    hours = str(cfg.get("round_hours", 6))
    scan, post = str(ROOT / "src" / "scan.py"), str(ROOT / "src" / "publish" / "post.py")
    with open(log_path, "a") as log:
        failed = []
        if not a.no_discover and step(log, "round 1/4 discover", [PY, "-u", scan, "--days", "1", "discover", "--add", "10"]):
            failed.append("discover")
        if step(log, f"round 2/4 scan the last {hours} hours and make one clip",
                [PY, "-u", scan, "--days", "2", "--vods", "1", "--since-hours", hours,
                 "--make", str(a.clips or 1), "--allow-none"]):
            failed.append("scan")
        if step(log, "round 3/4 give it the next slot", [PY, post, "plan", "--round"]):
            failed.append("plan")
        if "plan" in failed:
            log.write("\nPlanning failed. Skipping all sends.\n")
        elif cfg.get("auto_post"):
            if step(log, "round 4/4 send to the platforms", [PY, post, "send"]):
                failed.append("send")
            step(log, "one clip per slot", [PY, post, "settle"])
            if step(log, "did earlier posts go out", [PY, post, "check"]):
                failed.append("posts")
        else:
            if step(log, "round 4/4 send (auto_post is off: showing what would go out)", [PY, post, "send"]):
                failed.append("send")
            step(log, "one clip per slot", [PY, post, "settle"])
        step(log, "free disk space", [PY, str(ROOT / "src" / "cleanup.py")])
        summary = f"round finished {dt.datetime.now():%Y-%m-%dT%H:%M}" + (
            f" with problems in: {', '.join(failed)}" if failed else "")
        print(f"\n{summary}")
        log.write(f"\n{summary}\n")
    sys.exit(1 if failed else 0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-discover", action="store_true")
    ap.add_argument("--round", action="store_true",
                    help="a short round: one clip from the last few hours, into the next slot")
    ap.add_argument("--clips", type=int, help="clips to make (default: clips_per_day in config/posting.yaml)")
    ap.add_argument("--force", action="store_true", help="run even if today's run already finished")
    ap.add_argument("--quiet", action="store_true",
                    help="print only step names, times and exit codes; everything else goes to the log file")
    a = ap.parse_args()
    global QUIET
    QUIET = a.quiet

    # One run at a time, and one finished run a day: a manual run and the 10:00
    # timer must never work on the queue together or double the day's clips.
    # A held file lock, not a process search: a search also matches the
    # keep-awake wrapper and any shell whose command line mentions this script.
    (ROOT / "data").mkdir(exist_ok=True)
    lock = open(ROOT / "data" / "daily.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another daily run is in progress; not starting a second one")
    today_log = ROOT / "data" / "logs" / f"daily-{dt.date.today()}.log"
    # Only a clean finish counts: after a run that ended "with problems" the day
    # can simply be started again.
    if not a.round and not a.force and today_log.exists() and "daily run finished" in today_log.read_text().splitlines():
        sys.exit("today's run already finished (use --force to run again)")

    # The settings as the posting code reads them: a trial sends nothing, and
    # while live posting covers the night the day has fewer slots to fill.
    sys.path.insert(0, str(ROOT / "src" / "publish"))
    import post as posting
    cfg = posting.config()
    if a.round:
        (ROOT / "data" / "logs").mkdir(parents=True, exist_ok=True)
        run_round(a, cfg, today_log)
    n = a.clips or cfg.get("clips_per_day", 4)
    logs = ROOT / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    scan, post = str(ROOT / "src" / "scan.py"), str(ROOT / "src" / "publish" / "post.py")

    with open(logs / f"daily-{dt.date.today()}.log", "a") as log:
        failed = []
        if not a.no_discover:
            # Who is being clipped most in the last day, not the last week.
            if step(log, "1/5 discover", [PY, "-u", scan, "--days", "1", "discover", "--add", "10"]):
                failed.append("discover")
        # A day that is started a second time (after a run that ended with problems)
        # only makes what is still missing, never a second set of clips.
        today = dt.date.today().isoformat()
        try:
            made = sum(1 for i in json.loads((ROOT / "data" / "queue.json").read_text())
                       if str(i.get("created", ""))[:10] == today and i.get("status") != "skipped"
                       and not i.get("live"))             # the night's live clips are not the day's clips
        except (OSError, ValueError):
            made = 0
        left = n if a.force else max(0, n - made)        # --force: run the whole day again
        if not left:
            note = f"\n===== 2/5 today's {made} clips were already made; not making more ====="
            print(note, flush=True)
            log.write(note + "\n")
        # Only streams from the last two days (a stream that ran overnight counts as today's).
        elif step(log, "2/5 scan and make clips", [PY, "-u", scan, "--days", "2", "--vods", "1", "--make", str(left)]):
            failed.append("scan")
        if step(log, "3/5 plan the queue", [PY, post, "plan"]):
            failed.append("plan")
        if "plan" in failed:
            log.write("\nPlanning failed. Skipping all sends.\n")
        elif cfg.get("auto_post"):
            if step(log, "4/5 send to the platforms", [PY, post, "send"]):
                failed.append("send")
            if step(log, "did earlier posts go out", [PY, post, "check"]):
                failed.append("posts")
            step(log, "5/5 views so far", [PY, post, "stats"])
            step(log, "what is working", [PY, post, "report"])
            step(log, "followers", [PY, post, "growth"])
        else:
            if step(log, "4/5 send (auto_post is off: showing what would go out)", [PY, post, "send"]):
                failed.append("send")
        step(log, "free disk space", [PY, str(ROOT / "src" / "cleanup.py")])
        summary = "finished" + (f" with problems in: {', '.join(failed)}" if failed else "")
        print(f"\ndaily run {summary}")
        log.write(f"\ndaily run {summary}\n")
        t = progress.report("Daily run", 1, 1, summary, finished=True)
        del t
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
