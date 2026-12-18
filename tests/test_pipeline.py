"""End-to-end rehearsal of the business logic, with no real accounts or queue."""
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from src import scan
from src.publish import post, commerce
from src.moments import judge


def fresh(k, score=15, quality=8):
    return {"id": k, "status": "ready", "created": "2026-02-02T10:00:00", "scheduled_for": None,
            "video": k+".mp4", "streamer": k, "game": "Arcade", "score": score,
            "screening_passed": True, "campaign": "general", "permission": "organic test",
            "judge": dict(opening=quality, standalone=quality, payoff=quality, overall=quality),
            "hook": "Tied with seven seconds left", "captions": {"tiktok": "The final shot.",
                "instagram": "The final shot.", "youtube_title": "A last chance to score"},
            "views": {}, "request_id": None, "seconds": 15}


class Pipeline(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for folder in ["data", "config/campaigns"]:
            (self.root / folder).mkdir(parents=True)
        (self.root / "config/hashtags.yaml").write_text("games: {}\ncount: {}\ngeneral: []\n")
        (self.root / "config/streamers.yaml").write_text("streamers: [{name: blocked, status: declined}]")
        (self.root / "config/campaigns/general.yaml").write_text("slug: general\nplatforms_allowed: [tiktok, instagram, facebook, youtube, x]\npayout: {rate_per_1k_usd: 0}\n")
        self.cfg = dict(timezone="Africa/Cairo", slots=["03:00","18:00","22:00"], profile="fixture",
                        platforms=["facebook","tiktok","instagram","youtube","x"], facebook_page_id="fixture",
                        once_a_day={"youtube":"03:00","x":"03:00"}, review_required=["instagram"],
                        paused={"instagram":"2026-01-01"}, skip_channels=["ignored"], auto_post=True)
        self.now = dt.datetime(2026,2,2,11,tzinfo=ZoneInfo(self.cfg["timezone"]))
        for ctx in [mock.patch.object(post, "ROOT", self.root), mock.patch.object(scan, "ROOT", self.root),
                    mock.patch.object(post, "QUEUE", self.root / "data/queue.json"),
                    mock.patch.object(scan.progress, "report", return_value=0),
                    mock.patch.object(post, "client", side_effect=AssertionError("unexpected network"))]:
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_plan_multi_day(self):
        choices = []
        for i in range(14):
            items = [fresh("first",500,7),fresh("clear",80,10),fresh("last",22,6)]
            placed,changes=post.plan_fresh(self.cfg,items,self.now+dt.timedelta(days=i))
            self.assertEqual(changes,[])
            self.assertEqual(len(set(x["scheduled_for"] for x in placed)),3)
            for item in placed:
                args = post.upload_args(self.cfg,item)
                self.assertNotIn("instagram",args["platforms"])
                self.assertIn(item["streamer"],args["tiktok_title"])
                if "youtube" in args["platforms"]:
                    self.assertIn("T03:00",item["scheduled_for"])
                    self.assertIn("x",args["platforms"])
                    choices.append(item["id"])
                    if item["slot_policy"]=="standalone":
                        self.assertEqual(item["id"],"clear")
                else:
                    self.assertEqual(args["platforms"],["facebook","tiktok"])
        self.assertEqual(len(choices),14)
        self.assertGreaterEqual(choices.count("clear"),7)
        self.assertEqual(set(choices),{"first","clear","last"})

    def test_guard_send_and_dry_run(self):
        row=fresh("one")
        row["scheduled_for"]="2040-02-02T22:00:00+02:00"
        with mock.patch.dict(os.environ, CLIP_DRY_RUN="1"):
            self.assertEqual(post.send(self.cfg,[row],True),0)
            self.assertEqual(row["status"],"ready")
        for changes in [dict(campaign="other"),dict(sponsored=True),dict(screening_passed=False),
                        dict(streamer="blocked"),dict(streamer="ignored"),dict(permission="")]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                post.upload_args(self.cfg,dict(row,**changes))
        with self.assertRaises(ValueError):
            post.upload_args(dict(self.cfg, platforms=["unapproved"]), row)
        self.assertFalse(post.paused_at(dict(self.cfg,review_required=[]),self.now))
        self.assertIn("instagram",post.paused_at(self.cfg,self.now))

    def test_mixed_result_preserves_delivery_and_counts(self):
        row=fresh("game")
        row.update(status="scheduled",request_id="fake",scheduled_for="2026-02-03T03:00:00+02:00",
                   platforms=["facebook","youtube"])
        api=mock.Mock()
        api.get_status.return_value=dict(status="processing",total=2,completed=1,results=[
            dict(platform="facebook",success=True,post_url="https://example.org/post"),
            dict(platform="youtube",success=False,error_message="not yet",error_code="quota")])
        api.get_post_analytics.return_value={"platforms":{"facebook":{"as_of":"2026-02-04T03:20:00+02:00",
            "post_metrics":{"views":321,"likes":4}},"x":{"post_metrics":{"impressions":17}}}}
        with mock.patch.object(post,"client",return_value=api):
            self.assertEqual(post.check(self.cfg,[row]),1)
            self.assertEqual(row["status"],"posted")
            self.assertEqual(post.check(self.cfg,[row]),0)
            post.stats(self.cfg,[row])
            self.assertEqual(row["insights"]["facebook"]["24h"]["count"],321)
            self.assertEqual(post.video_views(row),321)
            api.get_status.return_value=dict(status="completed",total=2,results=[
                dict(platform="youtube",success=True,post_url="https://example.org/short")])
            self.assertEqual(post.check(self.cfg,[row]),0)
            self.assertEqual(row["checked"],"ok")
            self.assertEqual(len(row["urls"]),2)
            post.check(self.cfg,[row])
            self.assertEqual(api.get_status.call_count,3)
            api.upload_video.assert_not_called()
            api.cancel_scheduled.assert_not_called()

    def test_previously_successful_job_cannot_be_replaced(self):
        item=dict(fresh("locked"),status="scheduled",scheduled_for="2040-02-02T03:00:00+02:00",
                  request_id="partial",urls={"facebook":"https://example.org/ok"})
        api=mock.Mock()
        with mock.patch.object(post,"client",return_value=api), mock.patch.dict(os.environ, CLIP_DRY_RUN=""):
            post.resend(self.cfg,[item],["locked"])
            with self.assertRaises(SystemExit):
                post.post_now(self.cfg,[item],["locked"])
            self.assertEqual(item["status"],"scheduled")
            api.cancel_scheduled.assert_not_called()
            api.upload_video.assert_not_called()

    def test_failed_screening_cannot_fall_back(self):
        m=dict(streamer="pilot",status="approved",permission="fixture",vod_url="https://example.org/1",
               start=20,end=60,burst_start=48,credit="pilot",why="chat",campaign="general",score=70,chatters=9)
        rules=dict(skip_title_words=[],viewer_clip_every=3,viewer_clip_min_views=300,focus_game="",
                   focus_min_clips=0,focus_phase="off",max_per_streamer=2,compare_runs=0,same_stream_gap=60,
                   tournament_words=[],max_tournament_clips=0)
        with mock.patch.object(scan.subprocess,"run",return_value=SimpleNamespace(returncode=4)) as proc:
            self.assertEqual(scan.make_clips([m],rules,SimpleNamespace(make=1,allow_none=True)),0)
            self.assertEqual(proc.call_count,1)
            self.assertIn("--judge-only",proc.call_args.args[0])
            for rc in (1, 4, 0):
                proc.return_value = SimpleNamespace(returncode=rc)
                with self.subTest(rc=rc), self.assertRaises(SystemExit):
                    scan.make_clips([m],rules,SimpleNamespace(make=1,allow_none=False))
            proc.return_value = SimpleNamespace(returncode=3)
            self.assertEqual(scan.make_clips([m],rules,SimpleNamespace(make=1,allow_none=False)), 0)

    def test_simulation_reports_block_without_modifying_state(self):
        bad = dict(fresh("unsafe"), screening_passed=False, scheduled_for="2040-02-02T22:00:00+02:00")
        before = json.dumps(bad)
        self.assertEqual(post.send(self.cfg, [bad], False), 1)
        self.assertEqual(json.dumps(bad), before)

    def test_move_must_be_acknowledged_and_sent_once(self):
        item = dict(fresh("play"), scheduled_for="2040-02-02T22:00:00+02:00")
        item["video"] = str(self.root / "fixture.mp4")
        Path(item["video"]).touch()
        api = mock.Mock()
        api.upload_video.return_value = {"success":True, "job_id":"job", "request_id":"receipt"}
        with mock.patch.object(post, "client", return_value=api), mock.patch.dict(os.environ, CLIP_DRY_RUN=""):
            self.assertEqual(post.send(self.cfg, [item], True), 0)
            self.assertEqual(item["status"], "scheduled")
            self.assertEqual(item["platforms"], ["facebook","tiktok"])
            self.assertEqual(post.send(self.cfg, [item], True), 0)
            api.upload_video.assert_called_once()
            old = item["scheduled_for"]
            later = dt.datetime.fromisoformat(old) + dt.timedelta(days=1)
            for ack in (None, {}, {"success":False}):
                api.edit_scheduled.return_value = ack
                api.cancel_scheduled.return_value = ack
                post.apply_changes(self.cfg, [item], [("move", item, later)], True)
                self.assertEqual(item["scheduled_for"], old)
                with self.assertRaises(ValueError):
                    post.safe_cancel(api, item)
            api.edit_scheduled.return_value = {"success": True}
            post.apply_changes(self.cfg, [item], [("move", item, later)], True)
            self.assertEqual(item["scheduled_for"], later.isoformat())

    def test_cash_requires_actual_settlements(self):
        item = dict(fresh("win"), status="posted", urls={"facebook":"https://example.org/1"},
                    views={"facebook": 2000000})
        folder = self.root / "data"
        self.assertIn("USD 0.00", commerce.write_ledger([item],folder))
        payment = dict(clip_id="win",platform="facebook",event_id="one",state="settled",net_usd="5.26")
        events = [payment, payment, dict(payment, event_id="two",state="refunded",net_usd="2.11"),
                  dict(payment, event_id="three", state="pending"),
                  dict(payment, event_id="four", platform="youtube"), dict(payment, event_id="  ")]
        (folder / "settlements.jsonl").write_text("".join(json.dumps(x)+"\n" for x in events))
        result = commerce.write_ledger([item],folder)
        self.assertIn("USD 3.15", result)
        self.assertIn("2 confirmed events, 3 invalid", result)

    def test_structured_screening_without_model_access(self):
        video = self.root / "fixture.mp4"
        video.touch()
        approved = dict(what_happens="A shot ties the game.", moment_type="clutch", event_happened=True,
            chat_was_prompted=False, needs_earlier_context=False, watching_a_video=False, third_party_broadcast=False,
            broadcast_sources=[], reaction_box=[], unsafe_scene=False, claims_supported=True, sexual_content=False,
            readable_on_phone=True, reaction_in_clip=True, has_clear_moment=True, start="00:10", end="00:25",
            payoff_at="00:21", standalone=9, opening=8, payoff=9, overall=9, problems=[], hook="One shot to tie.",
            caption="A shot at the buzzer.", youtube_title="One last shot", names_in_text=[], question="",
            game_label_ok=True)
        with mock.patch.object(judge, "api_key", return_value=("", "fixture")),                 mock.patch.object(judge.genai, "Client") as make, mock.patch.object(judge.time, "sleep"):
            client = make.return_value
            client.files.get.return_value.state.name = "ACTIVE"
            call = client.models.generate_content
            for change in [{}, {"unsafe_scene":True}, {"third_party_broadcast":True},
                           {"broadcast_sources":["PGL"]}, {"claims_supported":False}]:
                call.return_value = SimpleNamespace(text=json.dumps(dict(approved, **change)))
                self.assertEqual(judge.judge(video, 40, burst=23, chat=[])["keep"], not change)
            call.return_value = SimpleNamespace(text=json.dumps(dict(approved, unsafe_scene="false")))
            with self.assertRaises(ValueError):
                judge.judge(video, 40, burst=23, chat=[])
            self.assertEqual(call.call_count, 7)
            self.assertEqual(client.files.delete.call_count, 6)

    def test_analytics_frequency_and_outage(self):
        now = dt.datetime.now(dt.timezone.utc)
        old = dict(fresh("old"), status="posted", request_id="request1", checked="ok",
                   scheduled_for=(now - dt.timedelta(days=10)).isoformat())
        recent = dict(old, id="young", request_id="request2",
                      scheduled_for=(now - dt.timedelta(hours=26)).isoformat())
        pending = dict(old, id="pending", status="scheduled")
        self.assertEqual(post.analytics_due([old, recent, pending], now), [recent, old])
        old["stats_checked_at"] = recent["stats_checked_at"] = now.isoformat()
        self.assertEqual(post.analytics_due([old, recent], now), [recent])
        self.assertIn(old, post.analytics_due([old], now + dt.timedelta(hours=24)))
        api = mock.Mock()
        api.get_post_analytics.side_effect = TimeoutError
        api.get_status.side_effect = TimeoutError
        pending.pop("checked")
        with mock.patch.object(post, "client", return_value=api):
            with self.assertRaises(SystemExit):
                post.stats(self.cfg, [recent])
            self.assertEqual(post.check(self.cfg, [pending]), 1)
            self.assertEqual(post.check(self.cfg, [pending]), 0)
            self.assertEqual(pending["checked"], "late")
            self.assertEqual(pending["status"], "scheduled")
            api.upload_video.assert_not_called()

    def test_missing_acknowledgement_blocks_duplicate_at_slot(self):
        old = dict(fresh("old"), status="scheduled", request_id="request1",
                   scheduled_for="2040-02-02T22:00:00+02:00")
        replacement = dict(fresh("new"), scheduled_for=old["scheduled_for"])
        self.assertEqual(post.send(self.cfg, [old, replacement], False), 1)
        self.assertEqual(replacement["status"], "ready")
        held = dict(fresh("round"), scheduled_for=None)
        post.plan_round(self.cfg,[old,held],dt.datetime.fromisoformat("2040-02-02T21:00:00+02:00"))
        self.assertNotEqual(held["scheduled_for"], old["scheduled_for"])

    def test_bonus_cannot_override_quality_or_missing_chat(self):
        one = dict(verdict=dict(rank=8, opening=8, standalone=8), score=10, chatters=5,
                   viewer_clips=1, chat_available=True)
        two = dict(one, verdict=dict(one["verdict"], rank=8.01), viewer_clips=0)
        bonus = {"chat + viewer clip": .1}
        self.assertLess(scan.candidate_order(one,bonus), scan.candidate_order(two,bonus))
        missing = dict(one,chat_available=False)
        self.assertEqual(scan.candidate_order(missing,bonus),scan.candidate_order(missing,{}))

    def test_editorial_checks(self):
        for text in ["You won't believe this!", "Wait for it...", "Caedrel lines up the shot, then this happens.",
                     "We need to learn to fly like", "Watch what happens next"]:
            self.assertFalse(judge.clean_hook(text),text)
        self.assertEqual(judge.clean_hook("Tied. Seven seconds left."),"Tied. Seven seconds left.")
        for text in ["watching PGL Major","opening an online casino","kicks a dog","graphic dismemberment"]:
            self.assertTrue(judge.blocked_material(text))
        self.assertFalse(judge.blocked_material("Kicks a soccer ball into the net."))
