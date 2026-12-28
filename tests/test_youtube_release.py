"""Exercise the live branching with fixture-only sessions and temporary state."""
from copy import deepcopy
import datetime as dt
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from deploy.merge_queue import merge
from src.publish import post, youtube_release as yt

CHANNEL = "UC" + "A" * 22
PROFILE = "fixture"
VIDEO = "tEstVideo_1"
URL = "https://www.youtube.com/watch?v=" + VIDEO
TARGET = dict(profile=PROFILE, channel_id=CHANNEL, handle="artist")
CAIRO = ZoneInfo("Africa/Cairo")


def response(data, status=200):
    res = Mock(status_code=status)
    res.json.return_value = data
    return res


class NativeShorts(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        cfg = root / "config"
        (cfg / "campaigns").mkdir(parents=True)
        (cfg / "campaigns/general.yaml").write_text("slug: general\nplatforms_allowed: [tiktok, instagram, facebook, youtube, x]\npayout: {rate_per_1k_usd: 0}\n")
        (cfg / "streamers.yaml").write_text("streamers: []")
        (cfg / "hashtags.yaml").write_text("games: {}\ncount: {}\ngeneral: []\n")
        (root / "fixture.mp4").write_bytes(b"test bytes")
        self.cfg = dict(timezone="Africa/Cairo", profile=PROFILE, youtube_early=TARGET,
                        platforms=["tiktok", "instagram", "youtube", "facebook", "x"],
                        once_a_day={"youtube":"03:00", "x":"03:00"}, review_required=["instagram"],
                        facebook_page_id="test-page", slots=["03:00","18:00","22:00"])
        self.item = dict(id="fixture", status="ready", streamer="tester", game="Arcade", views={},
                         created="2040-01-01T11:00:00+02:00", scheduled_for="2040-01-02T03:00:00+02:00",
                         video=str(root / "fixture.mp4"), screening_passed=True, permission="fixture",
                         campaign="general", judge=dict(overall=9), seconds=14, hook="Two seconds left",
                         captions=dict(youtube_title="The decisive goal", tiktok="The last shot.", instagram="Goal!"))
        self.ref = "fixture-2040-01-02-youtube"
        self.api = Mock()
        self.api.upload_video.return_value = dict(success=True, job_id="job", request_id="main")
        self.account = dict(username=CHANNEL, handle="@artist")
        self.api.session.get.return_value = response(dict(success=True, profile=dict(username=PROFILE,
                social_accounts={"youtube": self.account})))
        self.api.session.post.return_value = response(dict(success=True, request_id=self.ref), 202)
        for ctx in (patch.dict(os.environ, CLIP_DRY_RUN=""), patch.object(post, "ROOT", root),
                    patch.object(yt, "RETRY_WAIT", 0), patch.object(post, "QUEUE", root / "queue.json"), patch.object(post, "client", return_value=self.api),
                    patch("socket.socket.connect", side_effect=AssertionError("network disabled"))):
            ctx.start()
            self.addCleanup(ctx.stop)

    def send(self):
        self.assertEqual(post.send(self.cfg, [self.item], True), 0)
        self.assertEqual(json.loads((self.root / "queue.json").read_text())[0], self.item)
        return self.item

    def test_one_private_request_one_unchanged_social_slot(self):
        item = self.send()
        args = self.api.upload_video.call_args.kwargs
        self.assertEqual(args["platforms"], ["tiktok", "facebook", "x"])
        self.assertEqual(args["facebook_page_id"], "test-page")
        self.assertEqual(args["scheduled_date"], "2040-01-02T01:00:00Z")
        self.assertNotIn("privacyStatus", args)
        req = self.api.session.post.call_args
        self.assertEqual(req.args, ("https://api.upload-post.com/api/upload",))
        fields = req.kwargs["data"]
        self.assertFalse(req.kwargs["allow_redirects"])
        self.assertEqual(req.kwargs["headers"], {"Idempotency-Key": self.ref})
        for key in ("request_id", "external_id"):
            self.assertEqual(fields[key], self.ref)
        self.assertEqual(fields["platform[]"], "youtube")
        self.assertEqual(fields["user"], PROFILE)
        self.assertEqual(fields["youtube_title"], post.youtube_title(item))
        self.assertIn("tester", fields["youtube_description"])
        self.assertEqual(fields["privacyStatus"], "private")
        self.assertEqual(fields["youtube_publish_at"], args["scheduled_date"])
        self.assertEqual(fields["async_upload"], "true")
        self.assertNotIn("scheduled_date", fields)
        self.assertEqual(item["youtube_release"]["submission"], "submitted")
        self.assertEqual(item["status"], "scheduled")
        self.assertNotIn("results", item)
        post.send(self.cfg, [item], True)
        post.check(self.cfg, [item])
        self.api.get_status.assert_not_called()
        self.api.upload_video.assert_called_once()
        self.api.session.post.assert_called_once()

    def test_cairo_dst_and_date_reference(self):
        for month, utc in [(1, "01"), (7, "00")]:
            at = dt.datetime(2040, month, 2, 3, tzinfo=CAIRO)
            item = dict(self.item, scheduled_for=at.isoformat())
            release = yt.prepare(self.cfg, item, post.upload_args(self.cfg, item))
            self.assertEqual(release["publish_at"], f"2040-{month:02}-02T{utc}:00:00Z")
            self.assertEqual(release["request_id"], f"fixture-2040-{month:02}-02-youtube")

    def test_no_writes_on_dry_run_paused_or_failed_screen(self):
        with patch.dict(os.environ, CLIP_DRY_RUN="1"):
            post.send(self.cfg, [self.item], True)
        self.api.upload_video.assert_not_called()
        self.api.session.get.assert_not_called()
        self.assertEqual(post.send(self.cfg, [dict(self.item, screening_passed=False)], True), 1)
        self.api.upload_video.assert_not_called()
        self.cfg["review_required"].append("youtube")
        self.send()
        self.assertNotIn("youtube", self.api.upload_video.call_args.kwargs["platforms"])
        self.api.session.post.assert_not_called()

    def test_evening_and_legacy_sends_are_unchanged(self):
        self.item["scheduled_for"] = "2040-01-01T18:00:00+02:00"
        self.send()
        self.assertEqual(self.api.upload_video.call_args.kwargs["platforms"], ["tiktok", "facebook"])
        self.api.session.get.assert_not_called()
        self.api.session.post.assert_not_called()

    def test_wrong_channel_holds_short_and_other_platforms_continue(self):
        self.account["username"] = "UC" + "B"*22
        item = self.send()
        self.assertEqual(item["youtube_release"]["submission"], "channel_unverified")
        self.api.session.post.assert_not_called()
        self.api.get_status.return_value = self.social()
        self.assertEqual(yt.check(self.api, item, PROFILE, 20)[0], "partial")
        self.assertEqual(set(item["urls"]), {"tiktok", "facebook", "x"})

    def test_no_moving_or_partially_cancelling_native_release(self):
        item = self.send()
        with self.assertRaises(ValueError):
            post.safe_cancel(self.api, item)
        with self.assertRaises(SystemExit):
            post.post_now(self.cfg, [item], ["fixture"])
        post.resend(self.cfg, [item], ["fixture"])
        now = dt.datetime(2040, 1, 1, 12, tzinfo=CAIRO)
        placed, changes = post.plan_fresh(self.cfg, [item], now)
        self.assertEqual((placed, changes), ([], []))
        post.apply_changes(self.cfg, [item], [("move", item, now), ("withdraw", item, None)], True)
        self.api.cancel_scheduled.assert_not_called()
        self.api.edit_scheduled.assert_not_called()
        self.api.upload_video.assert_called_once()
        self.api.session.post.assert_called_once()

    def social(self):
        return dict(status="completed", request_id="main", results={
            p: dict(success=True, post_url="https://example.org/"+p) for p in ("tiktok", "facebook", "x")})

    def youtube(self):
        return dict(status="completed", request_id=self.ref, results=[
            dict(platform="youtube", success=True, platform_post_id=VIDEO, post_url=URL)])

    def test_quota_and_lost_upload_reply_do_not_resend_or_lose_other_links(self):
        self.api.session.post.side_effect = TimeoutError
        item = self.send()
        self.assertEqual(item["youtube_release"]["submission"], "unconfirmed")
        retry = dict(status="retryable", request_id=self.ref,
                     results={"youtube": dict(success=False, status="retryable", error_code="quota")})
        self.api.get_status.side_effect = [self.social(), retry, self.youtube(), self.youtube()]
        with patch("requests.get") as public:
            state, rows = yt.check(self.api, item, PROFILE, 11)
            self.assertEqual(state, "wait")
            self.assertEqual(rows["youtube"]["state"], "retryable")
            public.assert_not_called()
            public.return_value = response({}, 403)
            self.assertEqual(yt.check(self.api, item, PROFILE, 99)[0], "late")
            self.assertNotIn("youtube", item["urls"])
            public.return_value = response(dict(type="video", provider_name="YouTube",
                                               author_url="https://www.youtube.com/@artist"))
            self.assertEqual(yt.check(self.api, item, PROFILE, 155)[0], "ok")
            self.assertEqual(item["urls"]["youtube"], URL)
            self.assertEqual(item["youtube_release"]["video_id"], VIDEO)
            self.assertEqual(set(item["urls"]), set(item["platforms"]))
            self.assertFalse(post.delivery.needs_check(item))
        self.api.session.post.assert_called_once()
        self.api.upload_video.assert_called_once()

    def test_wrong_receipts_do_not_confirm(self):
        original = self.send()
        for extra in [dict(request_id="wrong"), dict(profile_username="wrong"),
                      dict(external_id="wrong"), dict(results={"youtube":dict(success=True,post_url="https://example.org/")})]:
            item = deepcopy(original)
            self.api.get_status.side_effect = [self.social(), dict(self.youtube(), **extra)]
            with patch("requests.get") as check:
                self.assertEqual(yt.check(self.api, item, PROFILE, 21)[0], "wait")
                self.assertNotIn("youtube", item["urls"])
                check.assert_not_called()

    def test_youtube_success_survives_social_check_outage(self):
        item = self.send()
        self.api.get_status.side_effect = [TimeoutError, self.youtube(), self.social()]
        with patch.object(yt, "visible", return_value=True):
            self.assertEqual(yt.check(self.api, item, PROFILE, 20)[0], "wait")
            self.assertEqual(item["urls"], {"youtube": URL})
            self.assertEqual(yt.check(self.api, item, PROFILE, 33)[0], "ok")
        self.assertEqual(len(item["urls"]), 4)

    def test_replaced_job_must_not_inherit_release(self):
        old = self.send()
        replacement = dict(id="fixture", request_id="new", status="scheduled", video=old["video"])
        result = merge([old], [dict(old, social_checked="wait")], [replacement])[0]
        self.assertNotIn("youtube_release", result)
        self.assertNotIn("social_checked", result)

    def test_temporary_channel_read_can_recover_but_rate_limits_hold(self):
        self.api.session.get.side_effect = [TimeoutError, self.api.session.get.return_value]
        with patch.object(yt.time, "sleep"):
            item = self.send()
        self.assertEqual(item["youtube_release"]["submission"], "submitted")
        self.assertEqual(self.api.session.get.call_count, 2)
        self.api.session.post.assert_called_once()
        self.api.session.get.side_effect = [response({}, 429)]
        self.assertEqual(yt._verify(self.api, item["youtube_release"]), "preflight_unavailable")
        self.assertEqual(self.api.session.get.call_count, 3)

    def test_config_mismatch_only_holds_youtube(self):
        self.cfg["youtube_early"] = dict(TARGET, profile="other")
        item = self.send()
        self.api.session.post.assert_not_called()
        self.assertEqual(item["youtube_release"]["submission"], "invalid_settings")
        self.assertNotIn("youtube", self.api.upload_video.call_args.kwargs["platforms"])

    def test_explicit_private_status_is_not_live(self):
        item = self.send()
        for where, name, status in [("top","privacyStatus","private"), ("row","visibility","unlisted"),
                                    ("row","status","scheduled")]:
            reply = self.youtube()
            (reply if where == "top" else reply["results"][0])[name] = status
            self.api.get_status.side_effect = [self.social(), reply] if not item.get("social_checked") else [reply]
            with patch.object(yt, "visible") as visible:
                self.assertEqual(yt.check(self.api, item, PROFILE, 15)[0], "wait")
                visible.assert_not_called()
            self.assertNotIn("youtube", item["urls"])

    def test_confirmed_id_survives_unavailable_reads_without_new_upload(self):
        item = self.send()
        self.api.get_status.side_effect = [self.social(), self.youtube(), TimeoutError]
        with patch.object(yt, "visible", side_effect=[False, True]):
            self.assertEqual(yt.check(self.api, item, PROFILE, 10)[0], "wait")
            self.assertNotIn("video_id", item["youtube_release"])
            self.assertEqual(yt.check(self.api, item, PROFILE, 61)[0], "ok")
            self.assertEqual(item["youtube_release"]["video_id"], VIDEO)
        self.api.session.post.assert_called_once()

    def test_real_sdk_multipart_uses_only_the_expected_destinations(self):
        from upload_post import UploadPostClient
        from email.parser import BytesParser
        from email.policy import default
        from requests import Response
        calls = []

        def send(request, **kwargs):
            res = Response()
            res.status_code = 200
            if request.method == "GET":
                self.assertEqual(request.url, "https://api.upload-post.com/api/uploadposts/users/fixture")
                body = self.api.session.get.return_value.json()
            else:
                self.assertEqual(request.url, "https://api.upload-post.com/api/upload")
                raw = b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.body
                form = BytesParser(policy=default).parsebytes(raw)
                fields = {}
                for part in form.iter_parts():
                    key = part.get_param("name", header="content-disposition")
                    fields.setdefault(key, []).append(part.get_payload(decode=True).decode())
                calls.append((fields, request.headers.get("Idempotency-Key")))
                body = dict(success=True, request_id=self.ref if len(calls) == 2 else "social")
            res._content = json.dumps(body).encode()
            return res

        with patch.object(post, "client", return_value=UploadPostClient("fixture")), patch("requests.Session.send", side_effect=send):
            item = self.send()
        self.assertEqual(item["youtube_release"]["submission"], "submitted")
        self.assertEqual(len(calls), 2)
        (social, first), (native, second) = calls
        self.assertIsNone(first)
        self.assertEqual(second, self.ref)
        self.assertEqual(social["platform[]"], ["tiktok", "facebook", "x"])
        self.assertEqual(native["platform[]"], ["youtube"])
        self.assertEqual(native["video"], social["video"])
        self.assertNotIn("youtube_publish_at", social)
        self.assertNotIn("scheduled_date", native)
        self.assertEqual(native["youtube_publish_at"], social["scheduled_date"])
        self.assertEqual(native["privacyStatus"], ["private"])

    def test_merged_success_retains_native_analytics_reference(self):
        initial = self.send()
        good = deepcopy(initial)
        good.update(status="posted", results={"youtube":dict(ok=True, url=URL, state="posted")})
        good["youtube_release"]["video_id"] = VIDEO
        other = deepcopy(initial)
        other.update(status="posted", results={"x":dict(ok=True, url="https://example.org/post", state="posted")})
        other["youtube_release"]["candidate_id"] = VIDEO
        combined = merge([initial], [good], [other])[0]
        self.assertEqual(combined["youtube_release"]["video_id"], VIDEO)
        self.assertNotIn("candidate_id", combined["youtube_release"])
        self.assertEqual(set(combined["urls"]), {"x", "youtube"})

    def real_receipt(self):
        """The shape Upload-Post returned on 28 December, with fixture values."""
        return dict(status="completed", completed=1, total=1, request_id=self.ref, external_id=self.ref, results=[
            dict(profile_username=PROFILE, platform="youtube", success=True, platform_post_id=VIDEO,
                 post_url=f"Scheduled on YouTube for 2040-01-02T01:00:00Z (private until then): {URL}",
                 error_message=None, request_id=self.ref, external_id=self.ref, job_id="provider-job")])

    def test_real_receipt_for_a_released_short_is_confirmed(self):
        item = self.send()
        self.api.get_status.side_effect = [self.social(), self.real_receipt(), self.real_receipt()]
        with patch.object(yt, "visible", side_effect=[False, True]):
            self.assertEqual(yt.check(self.api, item, PROFILE, 10)[0], "wait")
            self.assertNotIn("youtube", item["urls"])
            self.assertEqual(yt.check(self.api, item, PROFILE, 9000)[0], "ok")
        self.assertEqual(item["urls"]["youtube"], URL)
        self.assertEqual(item["youtube_release"]["video_id"], VIDEO)

    def test_real_analytics_reply_is_counted(self):
        item = self.send()
        item.update(results={"youtube": dict(ok=True, url=URL, state="posted")})
        item["youtube_release"]["video_id"] = VIDEO
        note = self.real_receipt()["results"][0]["post_url"]
        row = dict(success=True, platform_post_id=VIDEO, post_url=note, post_metrics=dict(views=44))
        res = dict(success=True, post=dict(request_id=self.ref, profile_username=PROFILE), platforms={"youtube": row})
        rows = post._analytics_rows(res, item, item["youtube_release"], PROFILE)
        self.assertEqual(rows["youtube"]["post_metrics"]["views"], 44)
        row["post_url"] = note.replace(VIDEO, "otherVideo1")
        self.assertEqual(post._analytics_rows(res, item, item["youtube_release"], PROFILE), {})

    def test_scheduled_sentence_must_match_exactly(self):
        note = self.real_receipt()["results"][0]["post_url"]
        self.assertEqual(yt.video_id(note), VIDEO)
        for bad in ("Sent to inbox: " + URL, note.replace("www.youtube.com", "example.org"), note + " extra", None):
            self.assertEqual(yt.video_id(bad), "")

    def test_job_id_is_ignored_only_beside_our_own_reference(self):
        original = self.send()
        for ref in ("wrong", None):
            item = deepcopy(original)
            reply = self.real_receipt()
            reply["results"][0]["request_id"] = ref
            self.api.get_status.side_effect = [self.social(), reply]
            with patch.object(yt, "visible") as visible:
                self.assertEqual(yt.check(self.api, item, PROFILE, 21)[0], "wait")
                visible.assert_not_called()

    def test_upload_the_provider_never_had_is_reported_then_settled(self):
        self.api.session.post.side_effect = TimeoutError("request detail")
        item = self.send()
        self.assertEqual(item["youtube_release"]["submission_error"], "TimeoutError")
        missing = RuntimeError("API request failed: No upload request found with this ID")
        self.api.get_status.side_effect = [self.social(), missing, TimeoutError, missing]
        self.assertEqual(yt.check(self.api, item, PROFILE, 100)[0], "late")
        self.assertEqual(item["results"]["youtube"]["error"], yt.UNKNOWN)
        self.assertEqual(yt.check(self.api, item, PROFILE, 2000)[0], "late")
        self.assertEqual(yt.check(self.api, item, PROFILE, 2001)[0], "partial")
        self.assertEqual(set(item["urls"]), {"tiktok", "facebook", "x"})
        self.assertFalse(post.delivery.needs_check(item))
        self.api.session.post.assert_called_once()

    MISSING = RuntimeError("API request failed: No upload request found with this ID")

    def test_one_retry_with_the_same_key_when_the_provider_never_had_it(self):
        accepted = self.api.session.post.return_value
        for first in (TimeoutError(), response({}, 502)):
            self.api.session.post.reset_mock()
            self.api.session.post.side_effect = [first, accepted]
            self.api.get_status.side_effect = [self.MISSING, self.MISSING]
            self.item.pop("request_id", None)
            self.item.pop("youtube_release", None)
            self.item["status"] = "ready"
            item = self.send()
            self.assertEqual(item["youtube_release"]["submission"], "submitted")
            self.assertTrue(item["youtube_release"]["first_error"])
            self.assertNotIn("submission_error", item["youtube_release"])
            one, two = self.api.session.post.call_args_list
            self.assertEqual(one.kwargs["headers"], two.kwargs["headers"])
            self.assertEqual(one.kwargs["data"], two.kwargs["data"])

    def test_retry_happens_once_only(self):
        self.api.session.post.side_effect = TimeoutError
        self.api.get_status.side_effect = self.MISSING
        self.assertEqual(self.send()["youtube_release"]["submission"], "unconfirmed")
        self.assertEqual(self.api.session.post.call_count, 2)

    def test_no_retry_without_two_clear_denials_or_after_any_other_answer(self):
        release = yt.prepare(self.cfg, self.item, post.upload_args(self.cfg, self.item))
        args = dict(youtube_title="t", youtube_description="d", tags=[])
        found = self.real_receipt()
        limited = OSError()
        limited.response = Mock(status_code=429)
        vague = RuntimeError("No upload request found in cache, upstream lookup timed out")
        for sent, answers in [
                (TimeoutError(), [found]), (TimeoutError(), [self.MISSING, found]),
                (TimeoutError(), [self.MISSING, TimeoutError()]), (TimeoutError(), [TimeoutError()]),
                (limited, []), (TimeoutError(), [vague]), (response(dict(success=True, request_id=self.ref), 500), []),
                (response({}, 429), []), (response({}, 400), []), (response({}, 200), []),
                (response(dict(success=True, request_id="other"), 202), [])]:
            self.api.session.post.reset_mock()
            self.api.session.post.side_effect = [sent]
            self.api.get_status.side_effect = answers
            self.assertEqual(yt.stage(self.api, dict(release), args, self.item["video"]), "unconfirmed")
            self.api.session.post.assert_called_once()

    def test_rejected_upload_keeps_its_reason(self):
        self.api.session.post.return_value = response(dict(success=False, message="Daily limit"), 429)
        item = self.send()
        self.assertEqual(item["youtube_release"]["submission_error"],
                         "HTTP 429: Daily limit, reply did not match our reference")
        release = item["youtube_release"]
        for reply, reason in [
                (dict(success=True, request_id=self.ref, results={"youtube": dict(success=False, error_message="Quota")}),
                 "HTTP 200, YouTube: Quota"),
                (dict(success=True, request_id="other", message="Upload accepted"),
                 "HTTP 200: Upload accepted, reply did not match our reference")]:
            self.api.session.post.return_value = response(reply)
            args = dict(youtube_title="t", youtube_description="d", tags=[])
            with patch.object(yt.dt, "datetime", wraps=dt.datetime) as clock:
                clock.now.return_value = dt.datetime(2039, 1, 1, tzinfo=dt.timezone.utc)
                self.assertEqual(yt.stage(self.api, release, args, item["video"]), "unconfirmed")
            self.assertEqual(release["submission_error"], reason)
