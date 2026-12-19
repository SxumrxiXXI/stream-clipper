"""No network or credentials. Every receipt and output directory is synthetic."""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from src.publish import post


def item(cid="stub", age=28):
    now = dt.datetime.now(dt.timezone.utc)
    return dict(id=cid, status="posted", request_id="req-" + cid,
                scheduled_for=(now - dt.timedelta(hours=age)).isoformat(),
                platforms=["facebook", "tiktok"], results={"facebook": {"ok": True},
                "tiktok": {"ok": False, "state": "inbox"}}, campaign="general")


def analytics(views=15, **fields):
    return {"success": True, "platforms": {"facebook": dict(
        success=True, post_metrics={"views": views, "shares": 3}, **fields)}}


class ReportingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "data").mkdir()
        self.api = Mock()
        self.cfg = dict(profile="fixture", platforms=["facebook", "tiktok"], timezone="Africa/Cairo")
        for ctx in (patch.object(post, "ROOT", self.root),
                    patch.object(post, "QUEUE", self.root / "data/queue.json"),
                    patch.object(post, "client", return_value=self.api)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_status_uses_job_endpoint_only_for_job_only_receipts(self):
        a = dict(item("1"), status="scheduled", response={"job_id": "req-1"}, results={},
                 platforms=["facebook"], job_id="local-render")
        b = dict(item("2"), status="scheduled", results={}, platforms=["facebook"],
                 response={"job_id": "another", "request_id": "req-2"})
        reply = dict(status="completed", results=[{"platform": "facebook", "success": True}])
        self.api.get_job_status.return_value = dict(reply, job_id="req-1", request_id="resolved")
        self.api.get_status.return_value = dict(reply, request_id="req-2")
        self.assertEqual(post.check(self.cfg, [a, b]), 0)
        self.api.get_job_status.assert_called_once_with("req-1")
        self.api.get_status.assert_called_once_with("req-2")
        self.api.get_post_analytics.return_value = dict(analytics(), post={"request_id": "resolved"})
        post.stats(self.cfg, [a])
        self.api.get_post_analytics.assert_called_once_with("resolved")
        self.assertEqual(a["views"]["facebook"], 15)
        self.api.upload_video.assert_not_called()

    def test_mismatched_profile_id_snapshots_nonpublic_and_unrequested_networks(self):
        job = item()
        for payload in (
            dict(analytics(), success=False),
            dict(analytics(), post={"request_id": "different"}),
            dict(analytics(), post={"profile_username": "different"}),
            dict(analytics(), job_id="other"),
            analytics(platform="tiktok"), analytics(request_id="foreign"),
            analytics(fallback_to_inbox=True), analytics(skipped=True),
            {"platforms": {"facebook": {"success": False, "profile_snapshot_latest": {"views": 10**6}}}},
            {"platforms": {"facebook": {"profile_snapshot_at_post_date": {"impressions": 10**6}}}},
            {"platforms": {"facebook": {"post_metrics_error": "unavailable", "views": 90}}},
            {"platforms": {"tiktok": {"post_metrics": {"views": 123}}}},
            {"platforms": {"x": {"impressions": 9999}}},
            {"platforms": {"facebook": {"post_url": "Video sent to Inbox (No Public URL)"}}},
            None, [], {"platforms": "wrong"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(post._rows(payload, job, "fixture"), {})
        old = {"request_id": "req-stub", "urls": {"facebook": "https://example.org/post"}}
        for rows in ([{"platform": "facebook", "views": 0}], {"facebook": {"views": 0}},
                     {"results": {"facebook": {"views": 0}}}):
            self.assertEqual(post._rows(rows, old)["facebook"]["views"], 0)

    def test_stale_or_foreign_metrics_cannot_replace_the_validated_reading(self):
        job = item()
        latest = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
        self.api.get_post_analytics.return_value = analytics(as_of=latest.isoformat())
        post.stats(self.cfg, [job])
        checked = job["stats_checked_at"]
        for payload in [dict(analytics(), post={"request_id": "wrong"}),
                        analytics(999, as_of=(latest - dt.timedelta(hours=2)).isoformat()),
                        analytics(888, as_of=(latest + dt.timedelta(days=3)).isoformat())]:
            job.pop("stats_attempted_at")
            self.api.get_post_analytics.return_value = payload
            with self.assertRaises(SystemExit):
                post.stats(self.cfg, [job])
            self.assertEqual(job["metrics"]["facebook"]["views"], 15)
            self.assertEqual(job["views"], {"facebook": 15})
            self.assertEqual(job["stats_checked_at"], checked)

    def test_scoped_snapshot_retains_timing_and_ids_for_legacy_posts(self):
        job = item()
        job.pop("platforms")
        stamp = dt.datetime.now(dt.timezone.utc).isoformat()
        identity = dict(request_id=job["request_id"], profile_username="fixture")
        reply = dict(analytics(as_of=stamp, next_refresh_at=stamp, profile_snapshot_latest={"views": 999}),
                     post=dict(identity, post_caption="no need to copy this"), next_refresh_at=stamp)
        reply["platforms"]["x"] = {"post_metrics": {"impressions": 999}}
        reply["platforms"]["tiktok"] = {"post_metrics": {"views": 888}}
        self.api.get_post_analytics.return_value = reply
        post.stats(self.cfg, [job])
        snapshot = json.loads((self.root / "data/stats_raw/stub.json").read_text())
        self.assertEqual(snapshot["post"], identity)
        self.assertEqual(snapshot["next_refresh_at"], stamp)
        self.assertEqual(set(snapshot["platforms"]), {"facebook"})
        fb = snapshot["platforms"]["facebook"]
        self.assertEqual((fb["as_of"], fb["next_refresh_at"]), (stamp, stamp))
        self.assertNotIn("profile_snapshot_latest", fb)
        self.assertEqual(job["views"], {"facebook": 15})

    def test_archive_rotates_without_displacing_sampling_windows(self):
        now = dt.datetime.now(dt.timezone.utc)
        old = [item(str(n), age=140) for n in range(120)]
        young = item("young")
        items = old + [young]
        first = post.analytics_due(items, now)
        self.assertEqual(first[0], young)
        self.assertEqual(len(first), post.STATS_BATCH)
        for i in first:
            i["stats_attempted_at"] = now.isoformat()
        self.assertEqual(post.analytics_due(items, now + dt.timedelta(minutes=4)), [])
        second = post.analytics_due(items, now + dt.timedelta(hours=3))
        self.assertEqual(second[0], young)
        self.assertEqual(second[1], old[post.STATS_BATCH - 1])
        self.assertTrue(all(i in first or i in second for i in items))

    def test_rate_limit_defers_remainder_and_keeps_previous_success(self):
        jobs = [item(str(n)) for n in range(3)]
        limit = RuntimeError()
        limit.status_code, limit.retry_after = 429, 1300
        self.api.get_post_analytics.side_effect = [analytics(), limit, analytics()]
        post.stats(self.cfg, jobs)
        self.assertEqual(self.api.get_post_analytics.call_count, 2)
        self.assertEqual(jobs[0]["views"], {"facebook": 15})
        self.assertNotIn("stats_checked_at", jobs[1])
        self.assertNotIn("stats_attempted_at", jobs[2])
        now = dt.datetime.now(dt.timezone.utc)
        self.assertEqual(post.analytics_due(jobs, now + dt.timedelta(minutes=20)), [])
        self.assertEqual(post.analytics_due(jobs, now + dt.timedelta(minutes=23))[0], jobs[2])
        self.assertEqual(post.load()[0]["views"], jobs[0]["views"])

    def test_missing_profile_reading_preserves_today_and_valid_zero_is_a_reading(self):
        path = self.root / "data/growth.csv"
        today = dt.datetime.now(ZoneInfo("Africa/Cairo")).date().isoformat()
        path.write_text(f"date,platform,followers,reach\n{today},facebook,17,777\n{today},tiktok,9,144\n")
        self.api.get_analytics.return_value = {"analytics": {"facebook": {"followers": 0, "views": 0, "reach": 900}}}
        post.growth(self.cfg)
        self.assertIn(f"{today},tiktok,9,144\n", path.read_text())
        self.assertIn(f"{today},facebook,0,0\n", path.read_text())
        before = path.read_text()
        for data in ({}, {"tiktok": {"views": 99}}, {"facebook": {"followers": True}},
                     {"facebook": {"success": False, "followers": 1}}, {"tiktok": {"followers": -2}}):
            self.api.get_analytics.return_value = {"analytics": data}
            with self.assertRaises(SystemExit):
                post.growth(self.cfg)
            self.assertEqual(path.read_text(), before)
        self.api.get_analytics.return_value = {"analytics": {"tiktok": {"followers": "11"}}}
        post.growth(self.cfg)
        self.assertIn(f"{today},tiktok,11,144\n", path.read_text())
        self.assertEqual(len(path.read_text().splitlines()), 3)
