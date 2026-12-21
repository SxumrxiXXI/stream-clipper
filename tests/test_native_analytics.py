"""Separate YouTube release and social receipts. Synthetic, offline only."""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from src.publish import post


def clip(cid="clip", age=26):
    slot = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age)
    return dict(id=cid, status="posted", scheduled_for=slot.isoformat(),
                request_id="social-" + cid, campaign="general", platforms=["facebook", "youtube"],
                results={"facebook": {"ok": True}, "youtube": {"ok": True}},
                youtube_release=dict(profile="fixture", request_id="yt-" + cid, video_id="abcDEF12345"))


def reading(request):
    return {"post": {"request_id": request, "profile_username": "fixture"},
            "platforms": {"facebook": {"post_metrics": {"views": 123 if request.startswith("social") else 999}},
                          "youtube": {"platform_post_id": "abcDEF12345",
                                      "post_metrics": {"views": 17 if request.startswith("yt-") else 999}}}}


class NativeAnalyticsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = Mock()
        self.cfg = {"profile": "fixture"}
        self.api.get_post_analytics.side_effect = reading
        for ctx in (patch.object(post, "ROOT", self.root),
                    patch.object(post, "QUEUE", self.root / "data/queue.json"),
                    patch.object(post, "client", return_value=self.api)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_receipts_and_snapshots_are_isolated(self):
        row = clip()
        post.stats(self.cfg, [row])
        self.assertEqual(self.api.get_post_analytics.call_args_list, [call("social-clip"), call("yt-clip")])
        self.assertEqual(row["views"], {"facebook": 123, "youtube": 17})
        for name, platform, receipt in [("clip.json", "facebook", "social-clip"),
                                        ("clip.youtube.json", "youtube", "yt-clip")]:
            snapshot = json.loads((self.root / "data/stats_raw" / name).read_text())
            self.assertEqual(list(snapshot["platforms"]), [platform])
            self.assertEqual(snapshot["post"]["request_id"], receipt)

    def test_no_native_lookup_before_public_release_or_for_another_profile(self):
        for case in ("unconfirmed", "different", "same"):
            row = clip()
            if case == "unconfirmed":
                row["results"]["youtube"] = {"ok": False, "state": "pending"}
            elif case == "different":
                row["youtube_release"]["profile"] = "other"
            else:
                row["youtube_release"]["request_id"] = row["request_id"]
            self.api.reset_mock()
            post.stats(self.cfg, [row])
            self.api.get_post_analytics.assert_called_once_with("social-clip")
            self.assertEqual(row["views"], {"facebook": 123})

    def test_foreign_native_identity_cannot_change_views(self):
        for keys, field in [
            (("post",), {"request_id": "other"}),
            ((), {"profile_username": "other"}),
            (("platforms", "youtube"), {"platform_post_id": "foreign"}),
            (("platforms", "youtube"), {"post_url": "https://youtu.be/abcDEF12346"}),
            (("platforms", "youtube", "post_metrics"), {"request_id": "other"}),
        ]:
            with self.subTest(field=field):
                row, other = clip(), reading("yt-clip")
                cursor = other
                for key in keys:
                    cursor = cursor[key]
                cursor.update(field)
                self.api.get_post_analytics.side_effect = [reading("social-clip"), other]
                post.stats(self.cfg, [row])
                self.assertEqual(row["views"], {"facebook": 123})
                self.assertNotIn("stats_checked_at", row["youtube_release"])

    def test_budget_counts_both_calls_and_rotates_after_one_sided_success(self):
        rows = [clip(str(n), age=120) for n in range(3)]
        with patch.object(post, "STATS_BATCH", 3):
            post.stats(self.cfg, rows)
            post.stats(self.cfg, rows)
        self.assertEqual(self.api.get_post_analytics.call_count, 3)
        self.assertEqual(rows[1]["views"], {"facebook": 123})
        self.assertNotIn("stats_attempted_at", rows[1]["youtube_release"])
        self.api.reset_mock()
        with patch.object(post, "STATS_BATCH", 4):
            post.stats(self.cfg, rows)
        self.api.get_post_analytics.assert_called_once_with("yt-1")
        self.assertEqual(rows[1]["views"], {"facebook": 123, "youtube": 17})

    def test_native_rate_limit_preserves_social_data_and_stops_batch(self):
        limited = RuntimeError()
        limited.status_code, limited.retry_after = 429, 1300
        rows = [clip(), clip("later")]
        self.api.get_post_analytics.side_effect = [reading("social-clip"), limited]
        post.stats(self.cfg, rows)
        self.assertEqual(self.api.get_post_analytics.call_count, 2)
        self.assertEqual(rows[0]["views"], {"facebook": 123})
        self.assertNotIn("stats_attempted_at", rows[1])
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=20)
        self.assertEqual(post.analytics_due(rows, when), [])
