"""Credential-free CLI rehearsal. Every queue and settings file is synthetic."""
import datetime as dt
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from zoneinfo import ZoneInfo


# Use isolated Python with no project paths inherited. Even a regression that
# ignores CLIP_DRY_RUN must fail before reading secrets or contacting a provider.
GUARD = """
import os, runpy, sys
def offline(event, args):
    if (event.startswith("socket.") or event in ("subprocess.Popen", "os.system")
            or (event == "import" and args[0].split(".")[0] == "upload_post")
            or (event == "open" and os.path.basename(str(args[0])) == ".env")):
        raise SystemExit("unexpected external access: " + event)
sys.addaudithook(offline)
sys.path.insert(0, os.path.abspath("src/publish"))
sys.argv = ["src/publish/post.py", *sys.argv[1:]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class OfflineRehearsal(TestCase):
    def test_three_daily_slots_and_publication_guards(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        publish = root / "src/publish"
        publish.mkdir(parents=True)
        for file in (Path(__file__).resolve().parents[1] / "src/publish").glob("*.py"):
            shutil.copyfile(file, publish / file.name)
        config = root / "config"
        (config / "campaigns").mkdir(parents=True)
        (root / "data").mkdir()
        queue = root / "data/queue.json"
        settings = dict(timezone="Africa/Cairo", auto_post=True, fresh_first=True,
                        slots=["03:00", "18:00", "22:00"], clips_per_day=3,
                        platforms=["tiktok", "instagram", "youtube", "x", "facebook"],
                        once_a_day={"youtube": "03:00", "x": "03:00"},
                        youtube_early=dict(profile="offline", channel_id="UC" + "a"*22, handle="artist"),
                        paused={"instagram": "2000-01-01"}, review_required=["instagram"],
                        skip_channels=["excluded"], profile="offline", facebook_page_id="fixture")
        (config / "posting.yaml").write_text(json.dumps(settings))
        (config / "hashtags.yaml").write_text("games: {}\ncount: {}\ngeneral: []\n")
        (config / "streamers.yaml").write_text("streamers: [{name: retired, status: declined}]")
        (config / "campaigns/general.yaml").write_text("slug: general\nplatforms_allowed: [tiktok, instagram, facebook, youtube, x]\npayout: {rate_per_1k_usd: 0}\n")
        tz = ZoneInfo(settings["timezone"])
        now = dt.datetime.now(tz)
        rows = []
        for num, (score, quality) in enumerate([(510, 8), (91, 10), (23, 7)], 1):
            cid = f"c{num:04d}"
            path = root / f"{cid}.mp4"
            path.touch()  # Only file existence is relevant to a scheduling rehearsal.
            rows.append(dict(id=cid, status="ready", request_id=None, scheduled_for=None, views={},
                             video=str(path), created=now.isoformat(), streamer=f"player{num}",
                             game="Arcade", seconds=15, score=score, screening_passed=True,
                             campaign="general", permission="synthetic organic fixture",
                             judge=dict(opening=quality, standalone=quality, payoff=quality, overall=quality),
                             hook="Seven seconds left", captions=dict(tiktok="A final shot.",
                                 instagram="A final shot.", youtube_title="Then this happens")))
        queue.write_text(json.dumps(rows))

        def cli(*args, exit_code=0):
            result = subprocess.run([sys.executable, "-I", "-B", "-c", GUARD, *args],
                                    cwd=root, env={"CLIP_DRY_RUN": "1", "HOME": str(root)},
                                    text=True, capture_output=True, timeout=15)
            self.assertNotIn("unexpected external access", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
            return result.stdout

        self.assertIn("placed 3 clips", cli("plan"))
        snapshot = queue.read_bytes()
        planned = json.loads(snapshot)
        self.assertEqual([r["id"] for r in planned], [r["id"] for r in rows])
        slots = {r["id"]: dt.datetime.fromisoformat(r["scheduled_for"]) for r in planned}
        self.assertCountEqual([d.astimezone(tz).strftime("%H:%M") for d in slots.values()], settings["slots"])
        for row in planned:
            slot = slots[row["id"]]
            self.assertGreaterEqual(slot, now + dt.timedelta(minutes=30))
            self.assertEqual(row["status"], "ready")
            self.assertIsNone(row["request_id"])
            if slot.hour == 3:
                self.assertIn(row["slot_policy"], ("standalone", "rotation"))
                self.assertEqual(row["slot_alternatives"], 3)
                if row["slot_policy"] == "standalone":
                    self.assertEqual(row["id"], "c0002")
        self.assertIn("placed 0 clips", cli("plan"))
        self.assertEqual(queue.read_bytes(), snapshot)
        preview = cli("send", "--yes", "--verbose")
        self.assertEqual(preview.count("YouTube private upload for native release"), 1)
        sent = re.findall(r"^would send\s+(c\d+)\s+.*?\s+->\s+(.+)$", preview, re.M)
        self.assertCountEqual([cid for cid, _ in sent], slots.keys())
        for cid, targets in sent:
            expected = ["tiktok", "facebook"]
            if slots[cid].hour == 3:
                expected += ["youtube", "x"]
            self.assertCountEqual(targets.split(", "), expected)
        for row in planned:
            self.assertIn(row["streamer"] + " on Twitch", preview)
        self.assertNotIn("Then this happens", preview)
        self.assertIn("Nothing was sent", preview)
        self.assertEqual(queue.read_bytes(), snapshot)

        for patch in (dict(streamer="excluded"), dict(broadcast_sources=["@RETIRED"]),
                      dict(screening_passed=False), dict(sponsored=True), dict(request_id="already-scheduled")):
            with self.subTest(patch=patch):
                blocked = json.loads(snapshot)
                blocked[0].update(patch)
                queue.write_text(json.dumps(blocked))
                unchanged = queue.read_bytes()
                message = cli("send", "--yes", "--only", "c0001", exit_code=1)
                self.assertIn("BLOCKED c0001", message)
                self.assertNotIn("would send", message)
                self.assertEqual(queue.read_bytes(), unchanged)
