"""Exercise the production ASS and video filter on a synthetic vertical clip."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import clip


class Burn(unittest.TestCase):
    def test_real_caption_and_reaction_render(self):
        run = subprocess.run
        if not shutil.which("ffmpeg") or " ass " not in run(
                ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout:
            self.skipTest("FFmpeg libass required and checked on the GitHub runner")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / "output" / "test"
            out.mkdir(parents=True)
            (root / "fonts").mkdir()
            src = out / "input.mp4"
            run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                 "color=black:s=720x1280:d=6:r=8,drawbox=x=0:y=438:w=160:h=110:c=lime:t=fill",
                 "-c:v", "libx264", "-preset", "ultrafast", str(src)], check=True)

            def local(cmd, **kwargs):
                if cmd[0] == "ffprobe":
                    return run(cmd, **kwargs)
                self.assertEqual(cmd[:6], ["docker", "compose", "exec", "-T", "backend", "ffmpeg"])
                args = [a.replace("/app/", str(root) + "/") for a in cmd[5:]]
                return run(args, **kwargs)

            edit = {}
            with patch.object(clip, "OPENSHORTS_DIR", root), patch.object(clip.subprocess, "run", side_effect=local), \
                    patch.object(clip, "caption_chunks", return_value=[(0, 5, "Final shot")]), \
                    patch.object(clip, "reaction_detail", side_effect=lambda v, *a: clip.editorial.detail_filter(*a)):
                url = clip.draw_text("test", "/videos/test/input.mp4", parts=[[0,6]], aspect=16/9,
                                     camp={"render":{"captions":{}}}, hook="One shot to tie", payoff=3,
                                     reaction_box=[0,0,270,222], edit=edit)
            self.assertTrue(edit["reaction_detail"])
            result = out / Path(url).name
            self.assertGreater(result.stat().st_size, 1000)
            for sec in (1, 4):
                data = run(["ffmpeg", "-v", "error", "-ss", str(sec), "-i", str(result),
                            "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                           check=True, capture_output=True).stdout
                self.assertEqual(len(data), 720*1280*3)
                # The game stays untouched. Text appears below the picture,
                # and the space above it carries the hook then the green inset.
                self.assertLess(max(data[720*3*600:720*3*750]), 25)
                self.assertGreater(max(data[720*3*850:720*3*1080]), 180)
                self.assertGreater(max(data[:720*3*430:3] if sec == 1 else data[1:720*3*430:3]), 180)

    def test_hook_reading_time_from_encoded_frames(self):
        run = subprocess.run
        if not shutil.which("ffmpeg") or " ass " not in run(
                ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout:
            self.skipTest("FFmpeg libass required and checked on the GitHub runner")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / "output" / "test"
            out.mkdir(parents=True)
            (root / "fonts").mkdir()
            run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=720x1280:d=5:r=12",
                 "-c:v", "libx264", "-preset", "ultrafast", str(out / "source.mp4")], check=True)

            def local(cmd, **kwargs):
                if cmd[0] == "ffprobe":
                    return run(cmd, **kwargs)
                self.assertEqual(cmd[:6], ["docker", "compose", "exec", "-T", "backend", "ffmpeg"])
                return run([a.replace("/app/", str(root)+"/") for a in cmd[5:]], **kwargs)

            history = []
            for arm in ("longer", "standard"):
                edit = {}
                with patch.object(clip, "OPENSHORTS_DIR", root), patch.object(
                        clip.subprocess, "run", side_effect=local), patch.object(
                        clip, "caption_chunks", return_value=[(0, 4, "Final shot")]):
                    url = clip.draw_text("test", "/videos/test/source.mp4", parts=[[0, 5]], aspect=16/9,
                                         camp={"render":{"captions":{}}}, payoff=4, edit=edit,
                                         hook="One last shot with the keeper out of position",
                                         reading_history=history)
                self.assertEqual(edit["reading_arm"], arm)
                history.append(edit)
                for at in (1, 2.08, 3.5):
                    image = run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out / Path(url).name),
                                 "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                capture_output=True, check=True).stdout
                    self.assertEqual(len(image), 720*1280)
                    self.assertEqual(max(image[:720*428]) > 160, at == 1 or (arm == "longer" and at == 2.08))
                    self.assertLess(max(image[720*460:720*815]), 30)
                    self.assertGreater(max(image[720*850:720*1080]), 160)
