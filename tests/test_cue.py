"""Offline fixtures for a single change to the two-second opening."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import clip


def verdict(**changes):
    return dict(dict(hook="Who covers the open goal?", start=3, picture="game", keep=True,
                     game_label_ok=True, readable_on_phone=True, claims_supported=True,
                     cue_subject="the last defender",
                     what_happens="The last defender reverses into the save."), **changes)


class CueTests(unittest.TestCase):
    def burn(self, v=None, *, history=(), edit=None, parts=None, duration=2, fail=False, **kwargs):
        v = verdict() if v is None else v
        edit = {} if edit is None else edit
        subject = clip.detail_cue(v, parts or [[3, 15]], set())
        with tempfile.TemporaryDirectory() as directory:
            def render(cmd, **options):
                if cmd[0] == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, "1080,1920")
                self.script = (Path(directory) / "uploads/txt_test.ass").read_text()
                return subprocess.CompletedProcess(cmd, int(fail), "", "fixture failure")

            with patch.object(clip, "OPENSHORTS_DIR", Path(directory)), \
                 patch.object(clip, "caption_chunks", return_value=[(.1, 1, "Ready")]), \
                 patch.object(clip.subprocess, "run", side_effect=render):
                clip.draw_text("test", "/videos/test.mp4", parts=parts or [[3, 15]], aspect=16/9,
                               camp={"render": {"captions": {}, "hook": {"duration_seconds": duration}}},
                               hook=v["hook"], edit=edit, reading_history=history, detail=subject,
                               featured=kwargs.pop("featured", True), payoff=kwargs.pop("payoff", 5), **kwargs)
        return edit

    def test_only_words_change(self):
        detail = self.burn()
        a = self.script
        self.assertEqual(detail["cue_arm"], "detail")
        self.assertEqual(detail["cue_stratum"], "featured")
        self.assertEqual(detail["hook_rendered"], "Watch the last defender")
        history = [dict(detail, cue_candidate="Watch the blue car", hook_rendered="Watch the blue car")]
        other = self.burn(history=history)
        self.assertEqual(other["cue_arm"], "stakes")
        self.assertEqual(other["hook_rendered"], verdict()["hook"])
        self.assertEqual(a.replace(detail["hook_rendered"], verdict()["hook"]), self.script)
        self.assertEqual(self.burn(history=history, featured=False)["cue_arm"], "detail")
        self.assertEqual(self.burn(history=[dict(history[0], status="failed")])["cue_arm"], "detail")
        self.assertNotIn("cue_arm", self.burn(history=[detail]))

    def test_short_unshifted_grounded_game_only(self):
        for changes in [dict(cue_subject=""), dict(cue_subject="the last defend"),
                        dict(cue_subject="the blue car"), dict(cue_subject=None),
                        dict(cue_subject="the end", what_happens="The end comes."),
                        dict(names_in_text=["Defender"]), dict(cue_subject="the {car}"), dict(cue_subject="the casino", what_happens="The casino"),
                        dict(picture="desk"), dict(claims_supported=False), dict(readable_on_phone=False),
                        dict(game_label_ok=False), dict(hook="Watch the ball"), dict(hook="Wait for it")]:
            with self.subTest(changes=changes):
                self.assertFalse(clip.detail_cue(verdict(**changes), [[3, 15]], set()))
        self.assertFalse(clip.detail_cue(verdict(), [[3, 15]], {"defender"}))
        self.assertFalse(clip.detail_cue(verdict(), [[4, 15]], set()))
        self.assertFalse(clip.detail_cue(verdict(), [[3, 4], [5, 15]], set()))

    def test_mutual_exclusion(self):
        for settings in [dict(before="Before"), dict(reaction_box=[1, 1, 2, 2]),
                         dict(edit={"setup_eligible": True}), dict(edit={"opening_eligible": True}),
                         dict(payoff=2), dict(duration=3), dict(history=None), dict(featured=None)]:
            with self.subTest(settings=settings):
                self.assertNotIn("cue_arm", self.burn(**settings))
        long = self.burn(verdict(hook="Who covers the empty goal with no time left?"))
        self.assertIn("reading_arm", long)
        self.assertNotIn("cue_arm", long)

    def test_failure_is_not_an_exposure(self):
        edit = {}
        with self.assertRaises(SystemExit):
            self.burn(edit=edit, fail=True)
        self.assertNotIn("cue_arm", edit)
        self.assertNotIn("hook_rendered", edit)

    def test_rotate_pair_order_instead_of_mirroring_caption_alternation(self):
        rows = []
        for phrase in ("the rear wheel", "the loose gate", "the front tire", "the red flag"):
            rows.append(self.burn(verdict(cue_subject=phrase, what_happens=f"{phrase} moves."), history=rows))
        self.assertEqual([row["cue_arm"] for row in rows], ["detail", "stakes", "stakes", "detail"])

    def test_public_copy_uses_original_stakes_and_keeps_attribution(self):
        item = dict(self.burn(), hook=verdict()["hook"], style="short", question="Who covers the open goal ?",
                    captions={"tiktok": "A teammate is backing up.", "instagram": "A teammate is backing up.",
                              "youtube_title": "Who covers the open goal?"},
                    streamer="Sample", game="Arcade")
        with patch.object(clip.queue, "hashtags", return_value=["#Arcade", "#Sample"]):
            for platform in ("x", "youtube", "tiktok", "facebook", "instagram"):
                body = clip.queue.caption(item, platform)
                self.assertEqual(body.count("Who covers"), 1)
                self.assertIn("Sample on Twitch", body)
                self.assertIn("#Arcade #Sample", body)
                self.assertNotIn(item["hook_rendered"], body)
            body = clip.queue.caption(dict(item, question="Would you stay back?"), "x")
            self.assertIn("Would you stay back?", body)
            for weak in ["Thoughts?", "Like and follow?", "A sentence", "What do you think?",
                         "Who did it better?", "Something " * 15 + "?"]:
                self.assertNotIn(weak, clip.queue.caption(dict(item, question=weak), "x"))
            item["captions"]["youtube_title"] = "Can a single rusty wheel hold?"
            self.assertTrue(clip.queue.youtube_title(dict(item, game="Rust")).endswith(" | Rust"))

    def test_title_already_names_the_game(self):
        for alias in ("GTA VI", "GTA6", "GTA 6", "Grand Theft Auto 6"):
            title = "A getaway with no wheels in " + alias
            item = dict(captions=dict(youtube_title=title), game="Grand Theft Auto VI")
            self.assertEqual(clip.queue.youtube_title(item), title)

    def test_encoded_cue_occupies_only_the_title_band_for_two_seconds(self):
        run = subprocess.run
        if not shutil.which("ffmpeg") or " ass " not in run(
                ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout:
            self.skipTest("FFmpeg libass required and checked on the GitHub runner")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / "output" / "test"
            out.mkdir(parents=True)
            (root / "fonts").mkdir()
            run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=720x1280:d=4:r=10",
                 "-c:v", "libx264", "-preset", "ultrafast", str(out / "source.mp4")], check=True)

            def local(cmd, **kwargs):
                if cmd[0] == "ffprobe":
                    return run(cmd, **kwargs)
                self.assertEqual(cmd[:6], ["docker", "compose", "exec", "-T", "backend", "ffmpeg"])
                return run([a.replace("/app/", str(root) + "/") for a in cmd[5:]], **kwargs)

            parts = [[3, 7]]
            first_frames = []
            for arm, history in [("detail", []), ("stakes", [dict(cue_arm="detail", cue_stratum="featured")])]:
                edit = {}
                with patch.object(clip, "OPENSHORTS_DIR", root), patch.object(
                        clip.subprocess, "run", side_effect=local), patch.object(
                        clip, "caption_chunks", return_value=[(0, 4, "Final shot")]):
                    url = clip.draw_text("test", "/videos/test/source.mp4", parts=parts, aspect=16/9,
                                         camp={"render": {"captions": {}}}, payoff=3, edit=edit,
                                         hook=verdict()["hook"], detail=clip.detail_cue(verdict(), parts, set()),
                                         featured=True, reading_history=history)
                self.assertEqual(edit["cue_arm"], arm)
                for at in (1, 2.2):
                    frame = run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out / Path(url).name),
                                 "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                capture_output=True, check=True).stdout
                    self.assertEqual(len(frame), 720*1280)
                    self.assertEqual(max(frame[:720*428]) > 160, at == 1)
                    self.assertLess(max(frame[720*460:720*815]), 30)
                    self.assertGreater(max(frame[720*850:720*1080]), 160)
                    if at == 1:
                        first_frames.append(frame[:720*428])
            self.assertGreater(sum((a > 160) != (b > 160) for a, b in zip(*first_frames)), 200)
