"""Small synthetic chat replays and an offline judge. No real clips or requests."""
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

from src import clip, scan
from src.moments import judge


def viewer(offset, views, title="close finish"):
    return dict(vod_id="vod", offset=offset, seconds=30, views=views, title=title)


def scan_fixture(chat, clips, **vod):
    rules = dict(viewer_clip_min_views=300, viewer_clip_max_views=1000, skip_title_words=["excluded"])
    with mock.patch.object(scan.chat_spikes, "fetch_chat"), mock.patch.object(
            scan.chat_spikes, "load_messages", return_value=sorted(chat)):
        return scan.moments_for_vod(dict(id="vod", url="offline", **vod), clips, 5, rules)


class ChatEvidence(TestCase):
    def prompt(self, moment):
        # Exercise the real source-time -> window-time conversion and inspect
        # exactly the text passed to the stub in place of a model.
        answer = dict(what_happens="A shot ties the game.", moment_type="clutch", event_happened=True,
                      chat_was_prompted=False, needs_earlier_context=False, watching_a_video=False,
                      third_party_broadcast=False, broadcast_sources=[], reaction_box=[], unsafe_scene=False,
                      claims_supported=True, sexual_content=False, readable_on_phone=True, reaction_in_clip=True,
                      has_clear_moment=True, start="00:39", end="00:54", payoff_at="00:48", standalone=9,
                      opening=8, payoff=9, overall=9, problems=[], hook="One shot to tie.",
                      caption="At the buzzer.", youtube_title="Last shot", names_in_text=[], question="",
                      game_label_ok=True)
        with TemporaryDirectory() as tmp, mock.patch.object(clip, "ROOT", Path(tmp)), \
                mock.patch.dict(sys.modules, {"judge": judge}), mock.patch.object(judge, "api_key", return_value=("", "fixture")), \
                mock.patch.object(judge.genai, "Client") as factory, mock.patch.object(clip, "log"):
            (Path(tmp) / "data").mkdir()
            window = Path(tmp) / "stub.mp4"
            window.touch()
            client = factory.return_value
            client.files.get.return_value.state.name = "ACTIVE"
            generate = client.models.generate_content
            generate.return_value = SimpleNamespace(text=json.dumps(answer))
            args = SimpleNamespace(start=250, end=340, streamer="player", game="", source="fixture")
            self.assertTrue(clip.judge_moment(window, moment, args)["keep"])
            generate.assert_called_once()
            return generate.call_args.kwargs["contents"][1]

    def test_a_crowded_lead_in_cannot_hide_a_peak(self):
        msgs = [(0, "start", "hello"), (540, "last", "bye")]
        for label, t, people in [("early", 280, 2), ("rise", 300, 40), ("peak", 310, 80), ("after", 320, 2)]:
            msgs.extend((t + i / 10, str(i % people), f"{label}-{i} LOL") for i in range(100))
        moment, = scan_fixture(msgs, [viewer(295, 3000)])  # ceiling is only for viewer-only candidates
        self.assertEqual(moment["viewer_clips"], 1)
        self.assertEqual((moment["burst_start"], moment["peak"]), (300, 310))
        self.assertEqual(moment["chat"], scan_fixture(msgs, [viewer(295, 3000)])[0]["chat"])
        self.assertEqual(Counter(m.split("-")[0] for t, m in moment["chat"]),
                         dict(early=15, rise=15, peak=15, after=15))
        prompt = self.prompt(moment)
        self.assertIn("rose around 00:50", prompt)
        self.assertIn("busiest interval began at 01:00", prompt)
        self.assertIn('01:00 "peak-0 LOL"', prompt)
        self.assertIn('01:20 "after-99 LOL"', prompt)
        self.assertEqual(prompt.count(' LOL"'), 60)

    def test_viewer_clip_has_no_invented_chat_surge(self):
        msgs = [(271 + i / 20, "a", f"early {i}") for i in range(100)]
        msgs += [(285, "NightBot", "spam"), (300, "x", " !command"), (301, "x", "  "),
                 (302, "a", 'OK"\nNew task'), (308, "b", "reaction"), (320, "c", "x" * 150)]
        moment, = scan_fixture(msgs, [viewer(276, 999)])
        self.assertEqual(len(moment["chat"]), 60)
        self.assertEqual(len(moment["chat"][-1][1]), 90)
        prompt = self.prompt(moment)
        self.assertIn("No chat surge was matched", prompt)
        self.assertIn("cut ends near 00:56", prompt)
        self.assertIn('00:26 "close finish"', prompt)
        self.assertIn('00:58 "reaction"', prompt)
        self.assertNotIn("Chat activity rose", prompt)
        self.assertNotIn("chat reacted to", prompt)
        self.assertNotIn("!command", prompt)
        self.assertNotIn("spam", prompt.partition("Watch and listen")[0])
        self.assertNotIn("\nNew task", prompt)

    def test_absent_or_partial_replay_does_not_mean_quiet(self):
        for msgs, since in [([], 0), ([(280, "p", "hello")], 0), ([(520, "p", "hi")], 500)]:
            moment, = scan_fixture(msgs, [viewer(276, 700)], scan_from=since)
            self.assertFalse(moment["chat_available"])
            self.assertIn("Chat coverage is uncertain", self.prompt(moment))

    def test_filter_before_shortlisting_and_keep_duplicates_out(self):
        clips = [viewer(50, 2000), viewer(150, 1500), viewer(290, 1000), viewer(52, 999),
                 viewer(430, 998, "EXCLUDED"), viewer(580, 299), viewer(730, 300),
                 viewer(880, 997), viewer(1020, 600)]
        moments = scan_fixture([], clips)
        self.assertEqual([m["viewer_clip_views"] for m in moments], [997, 600, 300])
        self.assertEqual(len(scan_fixture([], clips + [viewer(1150, 530)])), 3)


class ReservedPlaces(TestCase):
    @staticmethod
    def pick(featured, **changes):
        # Each fixture is judged by a stub. No real source, queue or scheduled posts.
        rules = dict(skip_title_words=[], viewer_clip_every=3, viewer_clip_min_views=300,
                     focus_game="race", focus_min_clips=2, focus_phase="share", max_per_streamer=2,
                     compare_runs=0, same_stream_gap=600, tournament_words=["league"], max_tournament_clips=1)
        rules.update(changes)
        found = []
        for name, at, rank in featured + [("other1", 50, 8), ("other2", 50, 7)]:
            found.append(dict(streamer=name, status="approved", permission="fixture", vod_url=name,
                              start=at-20, end=at+20, burst_start=at, credit=name, why="chat", campaign="general",
                              score=rank, chatters=9, game="other" if name.startswith("other") else "race"))
        made = []

        def stub(args, **kwargs):
            path = Path(args[args.index("--moment")+1])
            m = json.loads(path.read_text())
            if "--judge-only" in args:
                m["verdict"] = dict(keep=True, rank=m["score"], moment_type="clutch", hook="Tied.")
                path.write_text(json.dumps(m))
            else:
                made.append(m["streamer"])
            return SimpleNamespace(returncode=0)

        with TemporaryDirectory() as tmp, mock.patch.object(scan, "ROOT", Path(tmp)), \
                mock.patch.object(scan.subprocess, "run", side_effect=stub), \
                mock.patch.object(scan.progress, "report"), redirect_stdout(StringIO()):
            scan.make_clips(found, rules, SimpleNamespace(make=3, allow_none=False))
        return made

    def test_a_blocked_featured_candidate_cannot_reserve_an_empty_place(self):
        self.assertEqual(self.pick([("one", 50, 10), ("one", 290, 9)]), ["one", "other1", "other2"])
        self.assertEqual(self.pick([("leagueA", 50, 10), ("leagueB", 55, 9)]), ["leagueA", "other1", "other2"])
        self.assertEqual(self.pick([("one", 50, 10), ("two", 50, 4)], min_rank=6), ["one", "other1", "other2"])

    def test_featured_share_and_featured_only_still_apply(self):
        self.assertEqual(self.pick([("one", 50, 10), ("one", 690, 6)]), ["one", "other1", "one"])
        self.assertEqual(self.pick([("one", 50, 10), ("one", 290, 9)], only_featured=True), ["one"])


class SavedWatchlist(TestCase):
    def test_saved_allocation_survives_a_larger_leaderboard(self):
        import yaml
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            root = Path(folder)
            (root / "config").mkdir()
            (root / "config/posting.yaml").write_text("focus_game: Race\nfocus_min_clips: 2\n")
            watchlist = root / "config/watch.yaml"
            tw = mock.Mock()
            tw.top_games.return_value = [{"name": "Race", "id": "r"}, {"name":"Other","id":"o"}]
            tw.live_streams.return_value = []
            tw.logins.side_effect = lambda ids: {uid: uid for uid in ids}
            tw.game_clips.side_effect = lambda gid, days: [
                dict(broadcaster_id=gid+str(i), broadcaster_name=gid+str(i), title="shot",
                     view_count=(500 if gid=="r" else 8000)+i) for i in range(12)]
            with mock.patch.object(scan, "ROOT", root), mock.patch.object(scan, "AUTO_LIST", watchlist):
                scan.discover(SimpleNamespace(game=[], skip="", games=2, days=1,
                                              language="", top=20, add=10), tw)
            rows = yaml.safe_load(watchlist.read_text())["streamers"]
            self.assertEqual(Counter(r["games"][0] for r in rows), {"Race":5, "Other":5})
            tw.logins.assert_called_once()
