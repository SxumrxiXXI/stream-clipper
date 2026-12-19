"""Bounded, per-platform observations from the existing analytics response.

No credentials or SDK. Times are provider observation times relative to the
scheduled slot, not the time we polled or an inferred actual publication time.
"""
import datetime as dt
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo


VIEW_KEYS = ("views", "view_count", "video_views", "plays", "play_count")
PLATFORMS = ("facebook", "tiktok", "youtube", "instagram", "x")
SOURCES = ("chat", "chat + viewer clip", "viewer clip")
ENGAGEMENT_KEYS = ("likes", "comments", "shares", "favorites", "saves", "replies", "reposts",
                   "bookmarks", "quotes", "new_followers", "profile_views", "subscribers_gained",
                   "engaged_views", "avg_watch_seconds", "average_view_percentage", "reels_skip_rate")
UTC = dt.timezone.utc
CAIRO = ZoneInfo("Africa/Cairo")


def _time(s):
    try:
        value = dt.datetime.fromisoformat(s)
        return value.astimezone(UTC) if value.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number(x):
    return type(x) in (int, float) and 0 <= x < math.inf


def counter(platform: str, metrics: dict) -> tuple[str, int] | None:
    """Keep the original key even when only a proxy for views is available."""
    keys = ("impressions", *VIEW_KEYS, "reach") if platform == "x" else (*VIEW_KEYS, "impressions", "reach")
    for key in keys:
        n = metrics.get(key)
        if _number(n) and int(n) == n:
            return key, int(n)
    return None


def _engagement(platform, metrics, sample, payoff=None):
    for key in ENGAGEMENT_KEYS:
        if _number(metrics.get(key)):
            sample[key] = metrics[key]
    alternate = {"tiktok": "average_time_watched", "youtube": "average_view_duration_seconds"}.get(platform)
    if alternate and "avg_watch_seconds" not in sample and _number(metrics.get(alternate)):
        sample["avg_watch_seconds"] = metrics[alternate]
    if platform != "tiktok" or not sample["count"]:
        return
    # Upload-Post normalizes completion_rate to percent. The raw rate and
    # per-second retention are fractions, even when exactly 1.
    pct = metrics.get("completion_rate")
    fraction = metrics.get("full_video_watched_rate")
    if _number(pct) and pct <= 100:
        sample["completion_pct"] = pct
    elif _number(fraction) and fraction <= 1:
        sample["completion_pct"] = round(fraction * 100, 4)
    if isinstance(metrics.get("retention"), list):
        # Measure at the first whole second on or after the estimated event.
        # Do not interpolate gaps or use the final retention point as a proxy.
        marker = math.ceil(payoff) if _number(payoff) and 0 < payoff <= 30 else None
        seconds = {str(n) for n in (1, 2, 3, 5, 10, marker) if n}
        for point in metrics["retention"]:
            if not isinstance(point, dict):
                continue
            second = str(point.get("second"))
            rate = point.get("percentage")
            if second not in seconds or not _number(rate) or rate > 1:
                continue
            pct = round(rate * 100, 4)
            if second in {"1", "2", "3", "5", "10"}:
                sample.setdefault(f"hold_{second}s_pct", pct)
            if marker and second == str(marker):
                sample.setdefault("hold_payoff_pct", pct)
                sample["payoff_second"] = marker


def record(item: dict, rows: dict, now: dt.datetime | None = None) -> None:
    """Update only item['insights']. Each destination stores at most three samples."""
    slot = _time(item.get("scheduled_for"))
    now = now or dt.datetime.now(UTC)
    for platform, row in rows.items():
        if platform not in PLATFORMS or not isinstance(row, dict) or row.get("success") is False:
            continue
        metrics = row.get("post_metrics", row)
        value = counter(platform, metrics) if isinstance(metrics, dict) else None
        if not value:
            continue
        when = _time(row.get("as_of"))
        if when and (when > now + dt.timedelta(minutes=5) or (slot and when < slot)):
            continue
        age = (when - slot).total_seconds() / 3600 if when and slot else None
        key, n = value
        sample = {"metric": key, "count": n, "as_of": when.isoformat() if when else None,
                  "age_hours": round(age, 5) if age is not None else None}
        _engagement(platform, metrics, sample, item.get("payoff_s"))
        store = item.setdefault("insights", {}).setdefault(platform, {})
        latest = _time(store.get("latest", {}).get("as_of"))
        if not latest or (when and when >= latest):
            store["latest"] = sample
        # Keep reach and impressions out of video view comparisons. X is
        # explicitly an impressions series. Undated replies cannot backfill it.
        aligned = key == "impressions" if platform == "x" else key in VIEW_KEYS
        if age is None or not aligned:
            continue
        for start in (24, 72):
            label = f"{start}h"
            previous = _time(store.get(label, {}).get("as_of"))
            if start <= age < start + 24 and (not previous or when < previous):
                store[label] = sample.copy()


def apply_seed(items: list[dict], path: Path | str) -> int:
    """Fill missing time windows from the optional private snapshot. No latest writes.

    An ID alone can be reused after a queue merge. Require a unique match and
    the exact scheduled slot. Recompute ages and units through the live parser.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return 0
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("clips"), dict):
        return 0
    ids = Counter(i["id"] for i in items if isinstance(i.get("id"), str))
    added = 0
    for item in items:
        cid, slot = item.get("id"), item.get("scheduled_for")
        if not isinstance(cid, str) or not cid or ids[cid] != 1 or item.get("status") != "posted":
            continue
        entry = data["clips"].get(cid)
        if not isinstance(entry, dict) or not _time(slot) or entry.get("scheduled_for") != slot:
            continue
        platforms = entry.get("platforms")
        if not isinstance(platforms, dict):
            continue
        for platform, readings in platforms.items():
            if platform not in PLATFORMS or not isinstance(readings, list):
                continue
            metric = "impressions" if platform == "x" else "views"
            allowed = {"as_of", metric, *ENGAGEMENT_KEYS}
            if platform == "tiktok":
                allowed.update(("completion_rate", "retention"))
            scratch = {"scheduled_for": slot}
            for row in readings:
                if isinstance(row, dict) and metric in row and row.keys() <= allowed:
                    record(scratch, {platform: row})
            for label, sample in scratch.get("insights", {}).get(platform, {}).items():
                if label not in ("24h", "72h"):
                    continue
                store = item.setdefault("insights", {}).setdefault(platform, {})
                if label not in store:
                    store[label] = sample
                    added += 1
    return added


def _mature(items, now, start):
    """Wait out the full sampling interval so slow responses get equal time."""
    now = now or dt.datetime.now(UTC)
    seen = set()
    for item in items:
        when = _time(item.get("scheduled_for"))
        ident = item.get("id")
        if not when or not ident or ident in seen or item.get("status") != "posted":
            continue
        if dt.timedelta(hours=start + 24) <= now - when <= dt.timedelta(days=30):
            seen.add(ident)
            yield item, when.astimezone(CAIRO)


def _sample(item, platform, label="24h"):
    return item.get("insights", {}).get(platform, {}).get(label, {})


def _summary(samples):
    out = []
    for key, name in (("hold_3s_pct", "3s"), ("completion_pct", "finished"),
                      ("hold_1s_pct", "1s"), ("hold_2s_pct", "2s"), ("hold_5s_pct", "5s"),
                      ("hold_10s_pct", "10s"), ("hold_payoff_pct", "at event")):
        values = [s[key] for s in samples if key in s]
        if values:
            out.append(f"{name} {median(values):g}% (n={len(values)})")
    watched = [s["avg_watch_seconds"] for s in samples if "avg_watch_seconds" in s and s["count"]]
    if watched:
        out.append(f"watch {median(watched):.2f}s (n={len(watched)})")
    for key, label in (("shares", "shares"), ("new_followers", "follows"), ("subscribers_gained", "subs")):
        matched = [s for s in samples if key in s and s["count"] and s.get("metric") in VIEW_KEYS]
        if matched:
            rate = 1000 * sum(s[key] for s in matched) / sum(s["count"] for s in matched)
            out.append(f"{label}/1k {rate:.2f} (n={len(matched)})")
    return "  ".join(out)


def weekly(items, now):
    """Two full Cairo weeks, aligned by time since scheduled slot, organic only."""
    end = (now or dt.datetime.now(UTC)).astimezone(CAIRO).date() - dt.timedelta(days=2)
    rows = [(i, when.date()) for i, when in _mature(items, now, 24)
            if not i.get("live") and i.get("campaign") == "general"]
    lines = ["Organic clips · first reading at 24–48h, by posting date in Egypt",
             "View thresholds describe reach only. No campaign approval or earnings implied."]
    for offset in (7, 0):
        stop = end - dt.timedelta(days=offset)
        start = stop - dt.timedelta(days=7)
        clips = [i for i, day in rows if start <= day < stop]
        lines.append(f"{start} to {stop - dt.timedelta(days=1)} · {len(clips)} {'clip' if len(clips) == 1 else 'clips'}")
        for p in PLATFORMS:
            if p == "x":
                continue
            eligible = [i for i in clips if p in i.get("insights", {}) or i.get("urls", {}).get(p)
                        or i.get("results", {}).get(p, {}).get("ok")]
            if not eligible:
                continue
            samples = [s for i in eligible if (s := _sample(i, p)) and s.get("metric") in VIEW_KEYS]
            counts = [s["count"] for s in samples]
            row = f"  {p} {len(counts)}/{len(eligible)}"
            if counts:
                floors = "  ".join(f"{n:,}+ {sum(v >= n for v in counts)}/{len(counts)}"
                                   for n in (2000, 2500, 10000))
                row += f"  median {median(counts):g} views  {floors}  {_summary(samples)}"
            lines.append(row.rstrip())
    return lines


def digest(items: list[dict], now: dt.datetime | None = None) -> str:
    """Coverage and medians. Missing responses never become zero-view posts."""
    lines = ["Last 30 days, closed windows only. First reading by slot age. Samples/posts."]
    for start in (24, 72):
        mature = [i for i, _ in _mature(items, now, start)]
        lines.append(f"{start}–{start+24}h")
        for platform in PLATFORMS:
            expected = [i for i in mature if platform in i.get("insights", {})
                        or i.get("urls", {}).get(platform) or i.get("results", {}).get(platform, {}).get("ok")]
            if not expected:
                continue
            samples = [s for i in expected if (s := _sample(i, platform, f"{start}h"))]
            unit = "impressions" if platform == "x" else "views"
            typical = f"{median(s['count'] for s in samples):g}" if samples else "unavailable"
            lines.append(f"  {platform} {unit} {len(samples)}/{len(expected)}  median {typical}  "
                         f"{_summary(samples)}".rstrip())
            if start == 72:
                pairs = [(_sample(i, platform), _sample(i, platform, "72h")) for i in expected]
                paired = [(a, b) for a, b in pairs if a and b]
                resets = sum(a["count"] > 0 and b["count"] == 0 for a, b in paired)
                if resets:
                    lines.append(f"    check provider readings · positive to zero {resets}/{len(paired)} pairs")
    closed = [i for i, _ in _mature(items, now, 24)]
    tested = [i for i in closed if i.get("opening_test") in ("keep", "move")]
    if tested:
        lines.append("Opening test · 24–48h TikTok medians by delivered edit")
        for arm in ("keep", "move"):
            assigned = sum(i["opening_test"] == arm for i in tested)
            actual = [i for i in tested if i.get("opening_actual",
                      "move" if i.get("opening_moved") else "keep") == arm]
            lines.append(f"  assigned {arm} {assigned}, actual {arm} {len(actual)}  "
                         f"{_summary([_sample(i, 'tiktok') for i in actual])}".rstrip())
    setups = ("objective", "quote")
    if any(i.get("setup_actual") in setups for i in closed):
        lines.append("Setup test · 24–48h TikTok medians by delivered opening")
        for setup in setups:
            delivered = [i for i in closed if i.get("setup_actual") == setup]
            samples = [s for i in delivered if (s := _sample(i, "tiktok"))]
            lines.append(f"  {setup} {len(samples)}/{len(delivered)}  {_summary(samples)}".rstrip())
    policies = ("standalone", "rotation")
    if any(i.get("slot_policy") in policies for i in closed):
        lines.append("Slot test · 24–48h YouTube medians by selection policy")
        for policy in policies:
            samples = [_sample(i, "youtube") for i in closed if i.get("slot_policy") == policy]
            fields = [policy]
            for key, label in (("count", "views"), ("engaged_views", "engaged")):
                values = [s[key] for s in samples if key in s]
                typical = f"{median(values):g}" if values else "unavailable"
                fields.append(f"{label} {typical} (n={len(values)})")
            lines.append("  " + "  ".join(fields))
    reading = [i for i in closed if i.get("reading_arm") in ("standard", "longer")]
    if reading:
        lines.append("Hook reading time · TikTok at 24–48h. Compare within each line length.")
        for band in sorted({i["reading_band"] for i in reading if i.get("reading_band")}):
            for arm in ("standard", "longer"):
                arm_rows = [i for i in reading if i.get("reading_band") == band and i["reading_arm"] == arm]
                samples = [s for i in arm_rows if (s := _sample(i, "tiktok"))]
                lines.append(f"  {band} chars {arm} {len(samples)}/{len(arm_rows)}  {_summary(samples)}".rstrip())
    cues = [i for i in closed if i.get("cue_arm") in ("detail", "stakes")
            and i.get("cue_stratum") in ("featured", "other") and i.get("hook_rendered")]
    if cues:
        lines.append("On-screen wording · 24–48h by game group. Rates use only measured posts.")
        for group in ("featured", "other"):
            for arm in ("detail", "stakes"):
                shown = [i for i in cues if i["cue_stratum"] == group and i["cue_arm"] == arm]
                for p in PLATFORMS:
                    expected = [i for i in shown if p in i.get("insights", {}) or i.get("urls", {}).get(p)
                                or i.get("results", {}).get(p, {}).get("ok")]
                    if expected:
                        samples = [s for i in expected if (s := _sample(i, p))]
                        unit = "impressions" if p == "x" else "views"
                        typical = median(s["count"] for s in samples) if samples else "unavailable"
                        lines.append(f"  {group} {arm} {p} {len(samples)}/{len(expected)}  "
                                     f"median {typical} {unit}  {_summary(samples)}".rstrip())
    signal = length_signal(items, now)
    mode = "prefer 12–16s on ties" if signal["active"] else "no preference"
    lines.append(f"Duration · {mode} · two closed weeks · matched slots {signal['slots']} · "
                 f"12–16s n={signal['brief']}, over 16 to 18s n={signal['longer']}")
    lines.extend(weekly(items, now))
    return "\n".join(lines)


def source_bonuses(items: list[dict], now: dt.datetime | None = None) -> dict[str, float]:
    """Small tiebreak only, within equal quality/safety tiers.

    Compare TikTok completion in the same local slot and length band. A single
    viral clip, unequal volume, or strong results in just one group cannot win.
    """
    groups = defaultdict(lambda: defaultdict(list))
    for item, when in _mature(items, now, 24):
        source = item.get("found_by")
        seconds = item.get("seconds")
        if (source not in SOURCES or item.get("live") or item.get("campaign") != "general"
                or not _number(seconds) or seconds == 0):
            continue
        sample = _sample(item, "tiktok")
        pct = sample.get("completion_pct")
        if not _number(pct) or pct > 100 or not sample.get("count"):
            continue
        band = 0 if seconds <= 16 else 1 if seconds <= 19 else 2
        groups[when.hour, band][source].append((when.date(), pct))

    bonuses = {}
    for source in SOURCES:
        lifts, dates = [], []
        for bucket in groups.values():
            own = bucket.get(source, [])
            peers = [pct for key, vals in bucket.items() if key != source for _, pct in vals]
            if len(own) >= 2 and len(peers) >= 2:
                lifts.append(median(pct for _, pct in own) - median(peers))
                dates.extend(day for day, _ in own)
        if len(dates) >= 8 and len(set(dates)) >= 4 and sum(x >= 2 for x in lifts) >= 2:
            lift = median(lifts)
            if lift >= 2:
                bonuses[source] = round(min(.1, lift / 100), 4)
    return bonuses


def length_signal(items, now=None):
    """Use two closed weeks within the current 18s limit. Never shorten a cut.

    This is a conservative editorial tie-break, not an effect estimate. Require
    support at the same times of day, plus watch time and distribution guardrails.
    Missing coverage, weak support, or contradictory evidence means no preference.
    """
    end = (now or dt.datetime.now(UTC)).astimezone(CAIRO).date() - dt.timedelta(days=2)
    bands = ([], [])
    for item, when in _mature(items, now, 24):
        seconds = item.get("seconds")
        creator = item.get("streamer")
        if (not end - dt.timedelta(days=14) <= when.date() < end
                or item.get("live") or item.get("campaign") != "general"
                or not _number(seconds) or not 12 <= seconds <= 18
                or not isinstance(creator, str) or not creator.strip()):
            continue
        tt, fb = _sample(item, "tiktok"), _sample(item, "facebook")
        pct, watch = tt.get("completion_pct"), tt.get("avg_watch_seconds")
        if (not _number(pct) or pct > 100 or not _number(watch)
                or any(s.get("metric") not in VIEW_KEYS or not _number(s.get("count"))
                       or not s["count"] for s in (tt, fb))):
            continue
        bands[int(seconds > 16)].append((when, creator.strip().casefold(), pct, watch, tt["count"], fb["count"]))

    # A slot without comparable observations in both groups must not sway the decision.
    by_hour = [[r[0].hour for r in group] for group in bands]
    hours = {h for h in by_hour[0] if all(times.count(h) >= 2 for times in by_hour)}
    short, long = [[r for r in g if r[0].hour in hours] for g in bands]
    out = dict(active=False, brief=len(short), longer=len(long), slots=len(hours))
    if len(hours) < 2 or any(len(g) < 8 or len({r[0].date() for r in g}) < 4
            or len(set(r[1] for r in g)) < 3 or max(Counter(r[1] for r in g).values()) > len(g)/2
            for g in (short, long)):
        return out

    def mid(rows, field, hour=None):
        return median(r[field] for r in rows if hour is None or r[0].hour == hour)

    supported = sum(mid(short, 2, h) >= mid(long, 2, h) + 2 for h in hours)
    out["active"] = (supported >= 2 and mid(short, 2) >= mid(long, 2) + 2
                     and mid(short, 3) >= mid(long, 3)
                     and all(mid(short, k) >= mid(long, k) for k in (4, 5)))
    return out
