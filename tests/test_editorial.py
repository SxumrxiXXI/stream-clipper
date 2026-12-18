"""Free, offline checks. No credentials, source footage, accounts or API calls."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from src import clip
from render import editorial


def verdict():
    return dict(keep=True, watching_a_video=False, sexual_content=False, readable_on_phone=True,
                third_party_broadcast=False, broadcast_sources=[], event_happened=True,
                unsafe_scene=False, claims_supported=True,
                needs_earlier_context=False, chat_was_prompted=False, has_clear_moment=True,
                what_happens="A player misses the last shot.", hook="Tied. Seven seconds left.",
                caption="A chance to take the lead", youtube_title="One shot to win",
                start=3, end=15, payoff_at=10, rejected_because=[])


class SafetyTests(unittest.TestCase):
    def test_setup_assignment_and_render(self):
        quote = 'Moments before: "I can win this."'
        after = 'Seconds later: "We lost that one."'
        spec = {"pick": 2, "setup_featured": True}
        camp = {"render": {"captions": {}}}
        history, scripts = [], []
        with tempfile.TemporaryDirectory() as directory:
            def render(cmd, **kwargs):
                if cmd[0] == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, "1080,1920")
                scripts.append((Path(directory) / "uploads/txt_test.ass").read_text())
                return subprocess.CompletedProcess(cmd, 0, "")

            for pick, featured in [(2, True), (2, False), (1, True), (2, True)]:
                with patch.object(clip, "OPENSHORTS_DIR", Path(directory)), \
                     patch.object(clip, "caption_chunks", return_value=[(.1, 1, "Ready")]), \
                     patch.object(clip.subprocess, "run", side_effect=render):
                    edit = {"opening_eligible": False}
                    before = clip.select_setup(verdict(), dict(spec, pick=pick, setup_featured=featured),
                                               quote, history, edit, True)
                    self.assertTrue(edit["setup_eligible"])
                    clip.draw_text("test", "/videos/test.mp4", parts=[[0, 12]], aspect=16/9, camp=camp,
                                   hook="Duplicate title", before=before, after=after, payoff=4, edit=edit)
                    self.assertEqual(edit["setup_actual"], edit["setup_test"])
                    self.assertEqual(edit["setup_text"], before)
                    self.assertNotIn("Duplicate title", scripts[-1])
                    self.assertEqual(scripts[-1].count(",Line,,"), 1)
                    self.assertEqual(scripts[-1].count(after), 1)
                    history.append(edit)
        self.assertEqual([i["setup_test"] for i in history], ["quote", "quote", "quote", "objective"])
        self.assertIn(quote, scripts[0])
        self.assertEqual(scripts[0].replace(quote, verdict()["hook"]), scripts[-1])

    def test_setup_fallbacks_have_no_assignment(self):
        quote = 'Just before this: "I can win this."'
        for keep, hook, before, enabled in [
                (True, "Tied. Seven seconds left.", quote, True),
                (False, "Tied. Seven seconds left.", "", True),
                (False, "Tied. Seven seconds left.", quote, False),
                (False, "I can win this.", quote, True),
                (False, "Wait for it...", quote, True)]:
            edit = {"opening_eligible": keep}
            selected = clip.select_setup(dict(verdict(), hook=hook), {}, before, [], edit, enabled)
            self.assertEqual(before, selected)
            self.assertFalse(edit["setup_eligible"])
            self.assertTrue(edit["setup_reason"])
            self.assertNotIn("setup_test", edit)
            self.assertNotIn("setup_actual", edit)

    def test_final_words_and_approved_cut(self):
        # Word snapping adds speech that was outside the original clip. Check
        # the final timeline even though the cached verdict passed screening.
        for speech in ("Hello", "casino"):
            with self.subTest(speech=speech), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                (root / "data").mkdir()
                spec = root / "spec.json"
                approved = dict(verdict(), picture="game", moment_type="fail", names_in_text=[],
                                overall=8, opening=7, payoff=9, standalone=8, cost_usd=0)
                spec.write_text(json.dumps(dict(burst_start=50, peak=55, verdict=approved)))
                args = ["clip.py", "https://example.invalid/", "--permission", "fixture",
                        "--moment", str(spec), "--credit", "@sample", "--streamer", "Sample",
                        "--format", "classic"]
                camp = {"name": "Test", "clip": {"count_max": 1, "min_seconds": 10, "max_seconds": 18},
                        "render": {"fill": "landscape_blur"}, "post": {"hashtags": {"count_max": 4},
                        "handle": "tester", "caption": {"credit_streamer": True, "max_chars": 100}}}
                script = [{"start": 2.1, "end": 5, "text": speech + " World", "words": [
                    {"start": 2.1, "end": 2.4, "word": speech}, {"start": 4, "end": 5, "word": "World"}]}]
                with ExitStack() as ctx:
                    ctx.enter_context(patch.object(sys, "argv", args))
                    ctx.enter_context(patch.dict(os.environ, CLIP_PROGRESS_PARENT="1"))
                    ctx.enter_context(patch.object(clip, "ROOT", root))
                    for name, result in {
                        "blocked_channels": set(), "load_env": {"GEMINI_API_KEY": ""},
                        "load_campaign": camp, "ensure_backend": None, "fetch_window": root / "source.mp4",
                        "submit": "test", "wait": {"clips": [{}]}, "opening_look": (20, 40),
                        "spoken_lines": [(4, 5, 1)], "transcript_of": script,
                        "reframe": ("/videos/test.mp4", [[2, 16]]), "draw_text": "/videos/captioned.mp4",
                        "download": None, "preview": None,
                    }.items():
                        ctx.enter_context(patch.object(clip, name, return_value=result))
                    ctx.enter_context(patch.object(clip.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, "1920,1080")))
                    ctx.enter_context(patch.object(clip.queue, "load", return_value=[]))
                    judge = ctx.enter_context(patch.object(clip, "judge_moment"))
                    add = ctx.enter_context(patch.object(clip.queue, "add"))
                    if speech == "casino":
                        with self.assertRaises(SystemExit) as stop:
                            clip.main()
                        self.assertEqual(stop.exception.code, 3)
                        add.assert_not_called()
                    else:
                        clip.main()
                        add.assert_called_once()
                        row = add.call_args.args[0]
                        self.assertIs(row["screening_passed"], True)
                        self.assertEqual(row["seconds"], 14)
                        self.assertIn("@sample", row["captions"]["tiktok"])
                    judge.assert_not_called()

    def test_bad_verdict_or_blocked_footage(self):
        ok = verdict()
        self.assertFalse(clip.screening_problem(ok, {"vod_title": "Playing"}, "Player", {"arena"}))
        for v in [None, {}, {"keep": True}, dict(ok, keep="false"), dict(ok, watching_a_video=True),
                  dict(ok, third_party_broadcast=True), dict(ok, broadcast_sources=["@Arena"]),
                  dict(ok, sexual_content=True), dict(ok, rejected_because=["unsafe"]),
                  dict(ok, payoff_at=20)]:
            with self.subTest(v=v):
                self.assertTrue(clip.screening_problem(v, {}, "Player", {"arena"}))
        self.assertTrue(clip.screening_problem(ok, {"vod_title": "Watching ARENA"}, "Player", {"arena"}))
        self.assertTrue(clip.screening_problem(ok, {}, "Arena", {"arena"}))

    def test_no_automatic_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = Path(directory) / "moment.json"
            spec.write_text(json.dumps({"burst_start": 50, "peak": 55}))
            args = ["clip.py", "https://example.invalid/", "--permission", "fixture",
                    "--moment", str(spec), "--credit", "@example", "--streamer", "Example"]
            with patch.object(sys, "argv", args), patch.object(clip, "load_env", return_value={"GEMINI_API_KEY": ""}), \
                 patch.object(clip, "load_campaign", return_value={"name": "Test", "clip": {
                     "count_max": 1, "min_seconds": 10, "max_seconds": 18}}), \
                 patch.object(clip, "ensure_backend"), patch.object(clip, "blocked_channels", return_value=set()), \
                 patch.object(clip, "fetch_window", return_value=Path(directory) / "synthetic.mp4"), \
                 patch.object(clip, "judge_moment", return_value=None), patch.object(clip, "submit") as submit, \
                 patch.object(clip.queue, "add") as add, self.assertRaises(SystemExit) as stop:
                clip.main()
            self.assertEqual(stop.exception.code, 4)
            submit.assert_not_called()
            add.assert_not_called()

    def test_incomplete_quotes(self):
        for text in ["Okay, we need to learn to fly like", "When the player", "Did you see the...", "I ran to"]:
            self.assertFalse(editorial.complete_quote(text))
        self.assertTrue(editorial.complete_quote("I can't even go home."))

    @patch.object(clip, "silent_lead", return_value=1.2)
    @patch.object(clip, "opening_look", return_value=(0.8, 35))
    def test_eligible_opening(self, look, lead):
        cut = [[2, 17]]
        record = clip.opening_test("job", Path("test"), cut, 10, [{"opening_eligible": True,
                                   "opening_test": "keep"}], 10)
        self.assertEqual(record["opening_test"], "move")
        self.assertAlmostEqual(cut[0][0], 3.1)
        clip.record_opening(record, [[2, 17]])
        self.assertEqual(record["opening_actual"], "keep")
        self.assertNotIn("opening_moved", record)
        clip.record_opening(record, cut)
        self.assertEqual(record["opening_actual"], "move")
        self.assertAlmostEqual(record["opening_moved"], 1.1)
        for span, peak, motion in [(10, 8, 0.3), (16, 2, 0.7), (16, 8, 10)]:
            look.return_value = motion, 40
            parts = [[0, span]]
            info = clip.opening_test("job", Path("test"), parts, peak, [], 10)
            self.assertFalse(info["opening_eligible"])
            self.assertNotIn("opening_test", info)
            self.assertEqual(parts, [[0, span]])

    def test_phrase_breaks_and_timing(self):
        segs = [{"words": [{"word": w, "start": i * .15, "end": i * .15 + .14}
                           for i, w in enumerate("Wait! Where are you going?".split())]}]
        with patch.object(clip, "transcript_of", return_value=segs):
            chunks = clip.caption_chunks("job", [[0, 2]], 16)
        self.assertEqual(chunks[0][2], "Wait!")
        self.assertEqual(" ".join(c[2] for c in chunks), "Wait! Where are you going?")
        self.assertTrue(all(a[1] <= b[0] for a, b in zip(chunks, chunks[1:])))


class InsetTests(unittest.TestCase):
    def test_only_corner_webcams(self):
        for box in [[], None, [500, 200, 850, 650], [0, 0, 800, 950],
                    [0, 10, -1, 20], [0, 0, 10, 10], ["bad", 0, 200, 220]]:
            self.assertIsNone(editorial.corner_box(box, 1080, 608, 656))
        x, y, w, h = editorial.corner_box([700, 0, 1000, 240], 1080, 608, 656)
        self.assertTrue(656 <= y <= 1264-h and 0 <= x <= 1080-w)
        self.assertTrue(editorial.stable_face([(50, 40, 50, 50)] * 5, w, h))
        self.assertFalse(editorial.stable_face([(50, 40, 50, 50)] * 3, w, h))
        self.assertFalse(editorial.stable_face([(0, 40, 50, 50)] * 2 + [(180, 80, 60, 60)] * 3, w, h))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
    def test_preserves_gameplay_pixels(self):
        # Synthetic fixture contains a small green camera box on a blue game.
        graph = editorial.detail_filter((0, 298, 82, 46), 360, 218, .1, .9)
        result = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "color=blue:s=360x640:d=1:r=5,drawbox=0:298:82:46:green:t=fill",
             "-vf", graph, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
             check=True, capture_output=True, timeout=15)
        def pixel(frame, x, y):
            start = ((frame * 640 + y) * 360 + x) * 3
            return list(result.stdout[start:start+3])
        self.assertEqual(pixel(2, 180, 320), pixel(0, 180, 320))
        self.assertTrue(any(pixel(2, 180, y)[1] > 70 for y in range(218)))
        self.assertTrue(all(pixel(0, 180, y)[1] < 20 for y in range(218)))
