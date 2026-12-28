#!/usr/bin/env python3
"""The posting queue: give finished clips a time slot, send them, read their views.

    .venv/bin/python src/publish/post.py list            # what is queued
    .venv/bin/python src/publish/post.py plan            # give ready clips their time slots
    .venv/bin/python src/publish/post.py send            # schedule them on the platforms
    .venv/bin/python src/publish/post.py skip <id>       # drop a clip from the queue
    .venv/bin/python src/publish/post.py stats           # pull views for posted clips
    .venv/bin/python src/publish/post.py report          # which captions, games, slots work best
    .venv/bin/python src/publish/post.py growth          # followers per platform, day by day

Posting goes through Upload-Post (official platform APIs). `send` only prints
what it would do unless config/posting.yaml has auto_post: true, or you pass
--yes for that one run. The queue lives in data/queue.json; clip.py adds to it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

if __package__:
    from . import commerce, delivery, insights, youtube_release
else:
    import commerce, delivery, insights, youtube_release

ROOT = Path(__file__).resolve().parent.parent.parent
QUEUE = ROOT / "data" / "queue.json"
TRACKER = ROOT / "tracker.csv"


# --------------------------------------------------------------------------- #
def live_on(cfg: dict, day: dt.date) -> bool:
    """Is live posting (src/live.py) switched on for this date?"""
    start, until = str(cfg.get("live_start") or ""), str(cfg.get("live_until") or "")
    return bool(cfg.get("live")) and (not start or start <= day.isoformat()) and (not until or day.isoformat() <= until)


def config() -> dict:
    cfg = yaml.safe_load((ROOT / "config" / "posting.yaml").read_text())
    if os.environ.get("CLIP_DRY_RUN"):       # a trial: nothing is sent, whatever the file says
        cfg["auto_post"] = False
    # While live posting covers the coming night, the daily run fills only the
    # slots outside it (`live_day_slots`), and makes that many clips.
    tomorrow = dt.datetime.now(ZoneInfo(cfg["timezone"])).date() + dt.timedelta(days=1)
    if cfg.get("live_day_slots") and live_on(cfg, tomorrow):
        cfg["slots"] = [str(x) for x in cfg["live_day_slots"]]
        cfg["clips_per_day"] = len(cfg["slots"])
    return cfg


def load() -> list[dict]:
    items = json.loads(QUEUE.read_text()) if QUEUE.exists() else []
    insights.apply_seed(items, QUEUE.with_name("insights_seed.json"))
    return items


def save(items: list[dict]) -> None:
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text(json.dumps([{k: v for k, v in i.items() if k != "_held"} for i in items],
                              indent=1, ensure_ascii=False))
    tmp.replace(QUEUE)


def add(item: dict) -> None:
    """Called by clip.py for every finished clip."""
    items = load()
    if any(i["video"] == item["video"] for i in items):
        return
    # The live watcher numbers its clips apart (v0001 ...): it runs beside the daily
    # run, and two runs counting the same list would hand out the same number.
    prefix = "v" if os.environ.get("CLIP_LIVE") else "c"
    taken = [int(i["id"][1:]) for i in items if str(i.get("id", ""))[:1] == prefix and str(i["id"])[1:].isdigit()]
    number = max(taken, default=0) + 1 if prefix == "v" else max(len(items), max(taken, default=0)) + 1
    item = {"id": f"{prefix}{number:04d}", "status": "ready", "scheduled_for": None,
            **({"live": True} if prefix == "v" else {}),
            "request_id": None, "views": {}, "created": dt.datetime.now().isoformat(timespec="seconds"),
            **item}
    items.append(item)
    save(items)


def api_key() -> str:
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("UPLOAD_POST_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


def client():
    if os.environ.get("CLIP_DRY_RUN"):
        sys.exit("error: provider access disabled in a dry run")
    key = api_key()
    if not key:
        sys.exit("error: UPLOAD_POST_API_KEY is empty in .env (needs an Upload-Post plan that includes TikTok)")
    try:
        from upload_post import UploadPostClient
    except ImportError:
        sys.exit("error: run  .venv/bin/pip install upload-post")
    return UploadPostClient(key)


# --------------------------------------------------------------------------- #
def by_streamer(ready: list[dict]) -> list[dict]:
    """Round-robin across streamers, best score first within each."""
    by: dict[str, list] = {}
    for i in sorted(ready, key=lambda i: -float(i.get("score") or 0)):
        by.setdefault(i.get("streamer", ""), []).append(i)
    out = []
    while any(by.values()):
        for name in list(by):
            if by[name]:
                out.append(by[name].pop(0))
    return out


def dress(item: dict, items: list[dict]) -> None:
    """Give a newly placed clip its caption style and its Instagram hashtag arm."""
    if not item.get("style"):
        styled = sum(1 for i in items if i.get("style"))
        item["style"] = "long" if styled % 2 == 0 else "short"
    if "ig_tags" not in item:
        tagged = sum(1 for i in items if "ig_tags" in i)
        h = yaml.safe_load((ROOT / "config" / "hashtags.yaml").read_text())
        item["ig_tags"] = not (h.get("instagram_no_tags_test") and tagged % 2)


def once_a_day(cfg: dict) -> dict[str, dt.time]:
    """`once_a_day` from the config as {platform: slot time}; a value that is not a
    clock time ("03:00") is reported and left out rather than stopping the run."""
    out = {}
    for plat, slot in (cfg.get("once_a_day") or {}).items():
        try:
            out[str(plat)] = dt.time.fromisoformat(str(slot))
        except ValueError:
            if (plat, str(slot)) not in _WARNED:
                _WARNED.add((plat, str(slot)))
                print(f"warning: once_a_day {plat}: {slot!r} is not a time like \"03:00\"; ignoring it")
    return out


_WARNED: set = set()


def limited_at(cfg: dict, when: dt.datetime) -> frozenset:
    """The once-a-day platforms a clip posted at `when` goes to (their slot is then)."""
    local = when.astimezone(ZoneInfo(cfg["timezone"])).time().replace(second=0, microsecond=0)
    return frozenset(p for p, t in once_a_day(cfg).items() if t == local)


def paused_at(cfg: dict, when: dt.datetime) -> frozenset:
    """The platforms paused on `when`'s date (`paused` in the config). A value that
    is not a date keeps its platform paused: posting by mistake is the worse error."""
    day = when.astimezone(ZoneInfo(cfg["timezone"])).date()
    out = set(cfg.get("review_required") or [])
    for plat, until in (cfg.get("paused") or {}).items():
        try:
            if day <= dt.date.fromisoformat(str(until)):
                out.add(str(plat))
        except ValueError:
            if (plat, str(until)) not in _WARNED:
                _WARNED.add((plat, str(until)))
                print(f"warning: paused {plat}: {until!r} is not a date like 2027-01-12; keeping it paused")
            out.add(str(plat))
    return frozenset(out)


def assign_daily_slot(cfg: dict, fresh: list[dict], slots: list[dt.datetime]) -> None:
    """Change only fresh positions, keeping once-daily platforms and time slots fixed.

    Alternate by local date, so each weekday sees both arms. Rotate on control
    days and test a clear independent setup on the other days. Avoid creating
    consecutive posts from the same streamer just to win this comparison.
    """
    n = min(len(fresh), len(slots))
    daily = [idx for idx, slot in enumerate(slots[:n]) if limited_at(cfg, slot) - paused_at(cfg, slot)]
    if n < 2 or len(daily) != 1:
        return
    idx = daily[0]
    ordinal = slots[idx].date().toordinal()
    arm = "standalone" if ordinal % 2 else "rotation"

    def clarity(x):
        score = x.get("judge") or {}
        return (score.get("standalone", 0), score.get("opening", 0),
                score.get("payoff", 0), score.get("overall", 0))

    pool = fresh[:n]
    if arm == "standalone":
        priority = sorted(range(n), key=lambda j: clarity(pool[j]), reverse=True)
    else:
        priority = [(ordinal // 2 + j) % n for j in range(n)]

    def order(j):
        rest = pool[:j] + pool[j+1:]
        return rest[:idx] + [pool[j]] + rest[idx:]

    def repeats(j):
        sequence = order(j)
        return sum(a.get("streamer") == b.get("streamer") for a, b in zip(sequence, sequence[1:]))

    winner = min(priority, key=repeats)
    fresh[:n] = order(winner)
    fresh[idx].update(slot_policy=arm, slot_alternatives=n, slot_adjusted=winner != priority[0])


def plan_fresh(cfg: dict, items: list[dict], now: dt.datetime) -> tuple[list[dict], list[tuple]]:
    """Today's clips go out today.

    The clips made in this run take the next day's worth of slots. Clips from
    earlier days that are still waiting become a reserve: the best of them fill
    any slot today's run could not, the rest move behind, and one that could not
    go out within `reserve_days` of being made is withdrawn. Returns the newly
    placed clips and the changes to make to posts already at Upload-Post, as
    ("move", clip, new_time) or ("withdraw", clip, None).
    """
    tz = ZoneInfo(cfg["timezone"])
    soon = now + dt.timedelta(minutes=30)
    times = sorted(dt.time.fromisoformat(x) for x in cfg["slots"])
    # Existing ready jobs or confirmed deliveries must never be displaced on a retry.
    protected = {dt.datetime.fromisoformat(i["scheduled_for"]) for i in items if i.get("scheduled_for")
                 and (i["status"] == "ready" or delivery.has_success(i) or i.get("live") or i.get("youtube_release"))}
    slots, day = [], now.date()
    while len(slots) < len(times) * 12:
        slots += [w for w in (dt.datetime.combine(day, t, tz) for t in times) if w >= soon and w not in protected]
        day += dt.timedelta(days=1)
    keep_days = float(cfg.get("reserve_days", 3))

    # The night's live clips have their own times (post_live); they are never
    # planned, moved or withdrawn here.
    fresh = by_streamer([i for i in items if i["status"] == "ready" and not i["scheduled_for"] and not i.get("live")])
    reserve = [i for i in items if i["status"] == "scheduled" and i.get("scheduled_for") and not i.get("live")
               and dt.datetime.fromisoformat(i["scheduled_for"]) > soon]
    reserve = [i for i in reserve if not delivery.has_success(i) and not i.get("youtube_release")]
    reserve.sort(key=lambda i: ((i.get("judge") or {}).get("overall", 0), float(i.get("score") or 0)), reverse=True)

    placed, changes = [], []
    today, later = slots[:len(times)], slots[len(times):]
    assign_daily_slot(cfg, fresh, today)
    for item in fresh[:len(today)]:
        item["scheduled_for"] = today.pop(0).isoformat()
        dress(item, items)
        placed.append(item)
    free = today + later                      # gaps left in today's slots come first
    for item in fresh[len(times):] + reserve:
        made = dt.datetime.fromisoformat(item["created"])
        made = made if made.tzinfo else made.replace(tzinfo=tz)
        when = free[0]
        if item["status"] == "scheduled":
            # Upload-Post cannot change a scheduled post's platforms, so a clip already
            # there only moves to a slot that gets the same ones (YouTube and X only at 03:00).
            # The same goes for a paused platform: a clip sent with Instagram must not move
            # into Instagram's pause.
            at = dt.datetime.fromisoformat(item["scheduled_for"])
            sig = (limited_at(cfg, at), paused_at(cfg, at))
            when = next((w for w in free if (limited_at(cfg, w), paused_at(cfg, w)) == sig),
                        free[-1] + dt.timedelta(days=365))
        if when > made + dt.timedelta(days=keep_days):
            if item["status"] == "scheduled":
                changes.append(("withdraw", item, None))
            else:
                item["status"], item["note"] = "skipped", "more clips than slots on the day it was made"
            continue
        free.remove(when)
        if item["status"] == "scheduled":
            if dt.datetime.fromisoformat(item["scheduled_for"]) != when:
                changes.append(("move", item, when))
        else:
            item["scheduled_for"] = when.isoformat()
            dress(item, items)
            placed.append(item)
    return placed, changes


def plan_round(cfg: dict, items: list[dict], now: dt.datetime) -> list[dict]:
    """A round may fill a gap. Never book over an outstanding job."""
    tz = ZoneInfo(cfg["timezone"])
    soon = now + dt.timedelta(minutes=30)
    times = sorted(dt.time.fromisoformat(x) for x in cfg["slots"])
    busy = {dt.datetime.fromisoformat(i["scheduled_for"]) for i in items if i.get("scheduled_for")
            and (i.get("status") in ("ready", "scheduled", "posted") or delivery.has_success(i))}
    slots, day = [], now.date()
    while len(slots) < len(times) * 2:
        slots += [w for w in (dt.datetime.combine(day, t, tz) for t in times) if w >= soon and w not in busy]
        day += dt.timedelta(days=1)
    placed = []
    for item in by_streamer([i for i in items if i["status"] == "ready" and not i["scheduled_for"]
                             and not i.get("live")]):
        item["scheduled_for"] = slots.pop(0).isoformat()
        dress(item, items)
        placed.append(item)
    return placed


def settle(cfg: dict, items: list[dict], really: bool) -> None:
    """One clip per slot. Where a round put a newer clip into a slot that an
    older one held, the older one is withdrawn from Upload-Post, provided the
    newer one was handed over. A round's clip that could not be handed over is
    dropped instead, and the older clip keeps its slot."""
    really = really and not os.environ.get("CLIP_DRY_RUN")
    api = None
    by_slot: dict[str, list[dict]] = {}
    for i in items:
        if i.get("scheduled_for") and i["status"] in ("ready", "scheduled"):
            by_slot.setdefault(i["scheduled_for"], []).append(i)
    for slot, group in sorted(by_slot.items()):
        if len(group) < 2 or any(delivery.has_success(i) or i.get("youtube_release") for i in group):
            continue
        when = dt.datetime.fromisoformat(slot).strftime("%a %d %b %H:%M")
        group.sort(key=lambda i: str(i.get("created", "")))
        newest = group[-1]
        if newest["status"] == "ready":
            if really:                         # it never reached Upload-Post: the older clip stays
                newest["status"], newest["scheduled_for"] = "skipped", None
                newest["note"] = "made in a round but could not be handed to Upload-Post"
                print(f"DROPPED  {newest['id']}  {when}  (could not be sent; the clip already there stays)")
            else:
                for old in group[:-1]:
                    print(f"would withdraw  {old['id']}  {when}  ({newest['id']} is fresher)")
            continue
        for old in group[:-1]:
            job = (old.get("response") or {}).get("job_id")
            print(f"{'WITHDRAW' if really else 'would withdraw'}  {old['id']}  {when}  ({newest['id']} is fresher)")
            if not really:
                continue
            try:
                if old["status"] == "scheduled":
                    api = api or client()
                    safe_cancel(api, old)
                old["status"], old["scheduled_for"] = "skipped", None
                old["note"] = f"withdrawn: {newest['id']}, made in a later round, took its slot"
            except Exception as e:
                # Two clips in one slot would both go out: take the new one back instead.
                print(f"      could not withdraw it ({str(e)[:160]}); withdrawing {newest['id']} instead")
                try:
                    safe_cancel(api, newest)
                    newest["status"], newest["scheduled_for"] = "skipped", None
                    newest["note"] = "withdrawn: the clip it was to replace could not be withdrawn"
                except Exception as e2:
                    print(f"      could not withdraw that either ({str(e2)[:160]}): TWO CLIPS ARE SCHEDULED FOR {when}")
        save(items)
    save(items)


def apply_changes(cfg: dict, items: list[dict], changes: list[tuple], really: bool) -> None:
    """Carry out plan_fresh's moves and withdrawals at Upload-Post (or only print them)."""
    really = really and not os.environ.get("CLIP_DRY_RUN")
    api = client() if really and changes else None
    for what, item, when in changes:
        if delivery.has_success(item) or item.get("youtube_release"):
            continue
        job = (item.get("response") or {}).get("job_id")
        was = dt.datetime.fromisoformat(item["scheduled_for"]).strftime("%a %d %b %H:%M")
        if what == "move":
            print(f"{'MOVE' if really else 'would move'}  {item['id']}  {was} -> {when:%a %d %b %H:%M}")
            if really and job:
                try:
                    reply = api.edit_scheduled(
                        job, scheduled_date=when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        timezone=cfg["timezone"])
                    if not isinstance(reply, dict) or reply.get("success") is not True:
                        raise ValueError("provider did not confirm the move")
                    item["scheduled_for"] = when.isoformat()
                except Exception as e:
                    print(f"      could not move it ({str(e)[:160]}); it stays at {was}")
        else:
            print(f"{'WITHDRAW' if really else 'would withdraw'}  {item['id']}  {was}  (newer clips took its place)")
            if really and job:
                try:
                    safe_cancel(api, item)
                    item["status"], item["scheduled_for"] = "skipped", None
                    item["note"] = "withdrawn: newer clips took its place"
                except Exception as e:
                    print(f"      could not withdraw it ({str(e)[:160]}); it stays at {was}")
        save(items)


def plan(cfg: dict, items: list[dict], now: dt.datetime | None = None) -> list[dict]:
    """Give every ready clip the next free slot. Returns the clips it placed."""
    tz = ZoneInfo(cfg["timezone"])
    now = now or dt.datetime.now(tz)
    taken = {i["scheduled_for"] for i in items if i["scheduled_for"] and i["status"] != "skipped"}
    ready = [i for i in items if i["status"] == "ready" and not i["scheduled_for"]]
    if cfg.get("alternate_streamers"):
        # Round-robin across streamers, best score first within each.
        by: dict[str, list] = {}
        for i in sorted(ready, key=lambda i: -float(i.get("score") or 0)):
            by.setdefault(i.get("streamer", ""), []).append(i)
        ready = []
        while any(by.values()):
            for name in list(by):
                if by[name]:
                    ready.append(by[name].pop(0))
    placed, day = [], now.date()
    slots = [dt.time.fromisoformat(s) for s in cfg["slots"]]
    while ready:
        for t in slots:
            when = dt.datetime.combine(day, t, tz)
            # Leave half an hour so an upload is never scheduled in the past.
            if when < now + dt.timedelta(minutes=30) or when.isoformat() in taken or not ready:
                continue
            item = ready.pop(0)
            item["scheduled_for"] = when.isoformat()
            if not item.get("style"):
                styled = sum(1 for i in items if i.get("style"))
                item["style"] = "long" if styled % 2 == 0 else "short"
            if "ig_tags" not in item:
                tagged = sum(1 for i in items if "ig_tags" in i)
                h = yaml.safe_load((ROOT / "config" / "hashtags.yaml").read_text())
                item["ig_tags"] = not (h.get("instagram_no_tags_test") and tagged % 2)
            taken.add(when.isoformat())
            placed.append(item)
        day += dt.timedelta(days=1)
    return placed


def hashtags(item: dict, platform: str) -> list[str]:
    """Game tags, then the streamer, cut to the platform's count (general tags only when
    the game is unknown)."""
    h = yaml.safe_load((ROOT / "config" / "hashtags.yaml").read_text())
    game = item.get("game") or ""
    game_tags = h["games"].get(game) or (["#" + re.sub(r"\W+", "", game).lower()] if game else [])
    streamer = "#" + re.sub(r"\W+", "", item.get("streamer", "")).lower()
    if platform == "instagram" and item.get("ig_tags") is False:
        return []                                      # the no-hashtag test arm
    tags = [t for t in dict.fromkeys(game_tags[:2] + [streamer] + game_tags[2:] + ([] if game_tags else h["general"]))
            if len(t) > 1 and t not in h.get("banned", [])]
    tags = tags[: h["count"].get(platform, 3)]
    if platform == "youtube" and h.get("youtube_shorts_tag", False):
        tags.append("#shorts")
    return tags


def caption(item: dict, platform: str) -> str:
    """The text for one platform, in the clip's caption style, with credit and tags.

    Styles are compared against each other in `post.py report`:
      long  - the AI's descriptive caption
      short - just the hook line, the way most clip pages write
    """
    cap = item["captions"]
    base = cap["instagram"] if platform in ("instagram", "facebook") else cap["tiktok"]
    # Strip the credit that clip.py appended; it is rebuilt below in one format.
    base = re.sub(r"\s*\(🎥[^)]*\)?\s*$", "", base).strip()
    if item.get("style") == "short" and item.get("hook"):
        base = item["hook"].rstrip(".")
    # Name the channel in words: a Twitch login is not always the same handle
    # on Instagram or X, and an @ there could tag a stranger.
    # The streamer and the game are named in plain words on every platform: that
    # is what search and the recommenders read, more than the hashtags.
    game = item.get("game") or ""
    # Lead with who and where (13 Dec): TikTok and Instagram search read the
    # caption's opening words first, and the feed shows only its first line.
    short = SHORT_GAME.get(game, game)
    lead = f"{item['streamer']} in {short}: " if short else f"{item['streamer']}: "
    # Not on X: its 270 characters go to the question and the credit, which names both.
    if platform != "x" and item.get("streamer") and item["streamer"].lower() not in base[:60].lower():
        base = lead + base[:1].upper() + base[1:] if base else lead.rstrip(": ")
    credit = f"🎥 {item['streamer']} on Twitch · {game}" if game else f"🎥 {item['streamer']} on Twitch"
    tags = " ".join(hashtags(item, platform))
    # A separate question is useful only if it raises a real, different choice.
    ask = (item.get("question") or "").strip() if platform == "x" else ""
    if ask:
        words = re.findall(r"\w+", ask.casefold())
        if (len(ask) > 90 or not ask.endswith("?") or len(words) < 3
                or words == re.findall(r"\w+", base.casefold())
                or " ".join(words) in {"what do you think", "who did it better", "what are your thoughts"}
                or re.search(r"\b(subscribe|like and follow|follow for|comment below|tag a friend)\b", ask, re.I)):
            ask = ""
    room = (270 if platform == "x" else 2000) - len(credit) - len(tags) - len(ask) - 6
    if len(base) > room:
        base = base[: room - 1].rstrip() + "…"
    return "\n".join(x for x in (base, ask, credit, tags) if x)


SHORT_GAME = {"Counter-Strike": "CS2", "World of Warcraft": "WoW", "League of Legends": "LoL",
              "Grand Theft Auto V": "GTA", "Grand Theft Auto VI": "GTA 6"}


def youtube_title(item: dict) -> str:
    title = item["captions"]["youtube_title"].strip()
    game = item.get("game") or ""
    short = SHORT_GAME.get(game, game)
    if not title or re.search(r"\b(has a (funny|crazy|shocking) moment|then this happens|wait for it)\b", title, re.I):
        title = item.get("hook") or re.sub(r"\s*\(🎥.*$", "", item["captions"]["tiktok"]).strip()
    # People search Shorts by game: make sure the title names it.
    aliases = {game, short}
    if game == "Grand Theft Auto VI":
        aliases.update({"GTA VI", "GTAVI", "GTA6", "Grand Theft Auto 6"})
    named = any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", title, re.I)
                for w in aliases if w)
    if game and not named and len(title) + len(short) + 3 <= 95:
        title = f"{title} | {short}"
    return title[:95]


def upload_args(cfg: dict, item: dict, every_platform: bool = False) -> dict:
    """Exactly what is handed to Upload-Post for one clip."""
    commerce.check_organic(cfg, item, ROOT / "config")
    platforms = list(cfg["platforms"])
    if item.get("picture") == "real_life" and "instagram" in platforms:
        # Five of six IRL clips got no Instagram reach at all (13 Dec review):
        # a street seen through a phone camera is what Instagram's originality
        # matching flags first.
        platforms.remove("instagram")
    # Some platforms get one clip a day: the one in their slot (13 Dec 2026, at
    # Yousef's yes). YouTube's feed has sent about 5 views a Short since 20 Nov and
    # X about 1.5 a post; fewer re-uploads count in the account's favour.
    # A paused platform gets nothing posted on or before its date, `post.py now`
    # included. Instagram: 13 Dec 2026 to 12 Jan 2027, while its recommendations
    # are restricted for unoriginal content (Yousef's yes). A value that is not a
    # date keeps the platform paused: posting by mistake is the worse error.
    paused = paused_at(cfg, dt.datetime.fromisoformat(item["scheduled_for"]))
    platforms = [p for p in platforms if p not in paused]
    # A manual request still obeys the pause and commercial safeguards.
    if not every_platform:
        allowed = limited_at(cfg, dt.datetime.fromisoformat(item["scheduled_for"]))
        platforms = [p for p in platforms if p not in once_a_day(cfg) or p in allowed]
    if not platforms:
        raise ValueError("no eligible platforms at this slot")
    args = {
        "video_path": item["video"],
        "user": cfg["profile"],
        "platforms": platforms,
        "title": caption(item, "tiktok"),
        "tiktok_title": caption(item, "tiktok"),
        "instagram_title": caption(item, "instagram"),
        "x_title": caption(item, "x"),
        "facebook_title": caption(item, "facebook"),
        "youtube_title": youtube_title(item),
        "youtube_description": caption(item, "youtube"),
        "tags": [t.lstrip("#") for t in hashtags(item, "youtube")],
        "media_type": "REELS",
        "privacyStatus": "public",
        "selfDeclaredMadeForKids": False,
        "scheduled_date": dt.datetime.fromisoformat(item["scheduled_for"])
                            .astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timezone": cfg["timezone"],
    }
    if item.get("payoff_s"):
        # The cover is the moment itself, a third of a second into the payoff, not
        # whatever the first frame happens to be (13 Dec; no reach data either way).
        cover_ms = str(int(round((float(item["payoff_s"]) + 0.3) * 1000)))
        args["cover_timestamp"] = cover_ms          # TikTok
        args["thumb_offset"] = cover_ms             # Instagram
    if "facebook" in platforms:
        args["facebook_page_id"] = cfg.get("facebook_page_id", "")
        args["facebook_media_type"] = "REELS"
    if cfg.get("tiktok_mode") == "draft":
        args["post_mode"] = "MEDIA_UPLOAD"
    return args


def safe_cancel(api, item: dict) -> dict:
    """Refuse to cancel a job after the slot, on a delivery, or on ambiguous acknowledgement."""
    if item.get("youtube_release"):
        raise ValueError("separate YouTube release: check YouTube Studio and both receipts before withdrawing")
    job = (item.get("response") or {}).get("job_id")
    if (not job or delivery.has_success(item) or not item.get("scheduled_for")
            or dt.datetime.fromisoformat(item["scheduled_for"]) <= dt.datetime.now(dt.timezone.utc)):
        raise ValueError("cannot safely replace an elapsed or unverified job")
    result = api.cancel_scheduled(job)
    if not isinstance(result, dict) or result.get("success") is not True:
        raise ValueError("provider did not confirm cancellation")
    return result


def clear_cancelled_job(item: dict) -> None:
    for key in ("response", "results", "checked", "delivery_total", "platforms", "expected_platforms",
                "error", "urls", "insights", "metrics", "stats_attempted_at", "stats_checked_at",
                "stats_blocked_until", "analytics_request_id"):
        item.pop(key, None)
    item.update(request_id=None, status="ready", views={})


def send(cfg: dict, items: list[dict], really: bool, verbose: bool = False) -> int:
    """Hand the planned clips to Upload-Post. Returns how many could not be handed over."""
    really = really and not os.environ.get("CLIP_DRY_RUN")
    todo = [i for i in items if i["status"] == "ready" and i["scheduled_for"] and not i.get("_held")]
    todo.sort(key=lambda i: i["scheduled_for"])
    if not todo:
        print("nothing to send (run `post.py plan` first, or the queue is empty)")
        return 0
    if really and not cfg.get("profile"):
        sys.exit("error: set `profile` in config/posting.yaml to your Upload-Post profile name")
    if really and "facebook" in cfg["platforms"] and not cfg.get("facebook_page_id"):
        sys.exit("error: facebook is in `platforms` but facebook_page_id is empty")
    api = None
    blocked = 0
    for i in todo:
        try:
            if delivery.has_success(i) or i.get("request_id") or i.get("youtube_release"):
                raise ValueError("existing delivery or provider job")
            if really and dt.datetime.fromisoformat(i["scheduled_for"]) <= dt.datetime.now(dt.timezone.utc):
                raise ValueError("slot already elapsed")
            if any(other is not i and other.get("scheduled_for")
                   and dt.datetime.fromisoformat(other["scheduled_for"]) == dt.datetime.fromisoformat(i["scheduled_for"])
                   and other["status"] in ("scheduled", "posted") for other in items):
                raise ValueError("another job still holds this slot")
            args = upload_args(cfg, i)
            release = youtube_release.prepare(cfg, i, args)
        except ValueError as exc:
            print(f"BLOCKED {i['id']}: {exc}")
            blocked += 1
            if really:
                i.update(status="failed", error=str(exc))
                save(items)
            continue
        when = dt.datetime.fromisoformat(i["scheduled_for"]).strftime("%a %d %b %H:%M")
        print(f"{'SEND' if really else 'would send'}  {i['id']}  {when}  -> {', '.join(args['platforms'])}")
        print(f"      {Path(i['video']).name}   [caption style: {i.get('style', 'long')}]")
        if release:
            if release["submission"] == "invalid_settings":
                print("      YouTube held, verify destination and slot")
            else:
                print(f"      YouTube private upload for native release at {release['publish_at']}")
        if verbose:
            for plat in args["platforms"]:
                text = args["youtube_title"] + "\n" + args["youtube_description"] if plat == "youtube" else args[f"{plat}_title"]
                print(f"      --- {plat}")
                for line in text.splitlines():
                    print(f"          {line}")
        if not really:
            continue
        if not Path(i["video"]).exists():
            i["status"], i["error"] = "failed", "video file is gone"
            save(items)
            continue
        try:
            api = api or client()
            video = args.pop("video_path")
            social = args.copy()
            if release:
                social["platforms"] = [p for p in args["platforms"] if p != "youtube"]
                for key in ("youtube_title", "youtube_description", "tags", "privacyStatus", "selfDeclaredMadeForKids"):
                    social.pop(key)
            res = api.upload_video(video, **social)
            if res.get("success") is False or not (res.get("request_id") or res.get("job_id")):
                raise ValueError("provider did not confirm a job ID")
            i["platforms"] = list(args["platforms"])
            i["request_id"] = res.get("request_id") or res.get("job_id")
            i["status"] = "scheduled"
            i["response"] = {k: res[k] for k in ("success", "message", "job_id", "request_id") if k in res}
        except Exception as e:           # one bad clip must not stop the rest
            i["status"], i["error"] = "failed", str(e)[:300]
            print(f"      FAILED: {i['error']}")
        else:
            if release:
                i["youtube_release"] = release
                save(items)  # Save both references before the separate private transfer.
                release["submission"] = youtube_release.stage(api, release, args, video)
                why = release.get("submission_error")
                if release.get("first_error"):
                    print(f"      YouTube: sent again, the first upload never arrived ({release['first_error']})")
                print(f"      YouTube: {release['submission']}" + (f" ({why})" if why else ""))
        save(items)
    if not really:
        print("\nNothing was sent. Set auto_post: true in config/posting.yaml, or add --yes for this run.")
    return sum(1 for i in todo if i["status"] == "failed") if really else blocked


def post_now(cfg: dict, items: list[dict], ids: list[str], every_platform: bool = True) -> None:
    """Publish these clips immediately on every platform in the config. With
    every_platform False (live clips), a platform in `once_a_day` only if its slot is now.

    A clip that already has a slot in Upload-Post is withdrawn there first, so it
    cannot go out a second time when its slot comes round.
    """
    if os.environ.get("CLIP_DRY_RUN") or len(set(ids)) != len(ids):
        sys.exit("immediate posting blocked during a trial or for duplicate ids")
    api = client()
    tz = ZoneInfo(cfg["timezone"])
    for cid in ids:
        hit = [i for i in items if i["id"] == cid]
        if not hit:
            sys.exit(f"error: no clip with id {cid}")
        i = hit[0]
        if i.get("youtube_release") or delivery.has_success(i) or (i["status"] == "ready" and i.get("request_id")):
            sys.exit(f"error: {cid} has delivery evidence or an existing request")
        if i["status"] not in ("ready", "scheduled"):
            sys.exit(f"error: {cid} is {i['status']}; only ready or scheduled clips can be posted")
        if not Path(i["video"]).exists():
            sys.exit(f"error: the video file for {cid} is gone")
    for cid in ids:
        i = next(i for i in items if i["id"] == cid)
        upload_args(cfg, {**i, "scheduled_for": dt.datetime.now(tz).isoformat()}, every_platform)
        if i["status"] == "scheduled":
            res = safe_cancel(api, i)
            clear_cancelled_job(i)
            print(f"{cid}: slot withdrawn ({res.get('message') or res})")
        i["scheduled_for"] = dt.datetime.now(tz).isoformat(timespec="seconds")
        i["status"] = "ready"
        save(items)
        args = upload_args(cfg, i, every_platform)
        args.pop("scheduled_date"), args.pop("timezone")
        video = args.pop("video_path")
        print(f"POST NOW  {cid}  -> {', '.join(args['platforms'])}   {Path(video).name}")
        try:
            res = api.upload_video(video, **args)
            if res.get("success") is False or not (res.get("request_id") or res.get("job_id")):
                raise ValueError("provider did not confirm a job ID")
            i["platforms"] = list(args["platforms"])
            i["request_id"] = res.get("request_id") or res.get("job_id")
            i["status"] = "scheduled"          # `stats` turns this into posted once views come back
            i["response"] = {k: res[k] for k in ("success", "message", "job_id", "request_id") if k in res}
            print(f"      accepted: request {i['request_id']}")
        except Exception as e:
            i["status"], i["error"] = "failed", str(e)[:300]
            print(f"      FAILED: {i['error']}")
        save(items)


def live_room(cfg: dict, items: list[dict], when: dt.datetime) -> tuple[bool, str]:
    """May a live clip be placed at `when`? -> (yes or no, why not).

    Not if another clip already holds that time (within 20 minutes of it), and
    not beyond `live_max_per_day` live clips on that calendar day."""
    tz = ZoneInfo(cfg["timezone"])
    placed = [(dt.datetime.fromisoformat(i["scheduled_for"]).astimezone(tz), i) for i in items
              if i["status"] in ("ready", "scheduled", "posted") and i.get("scheduled_for")]
    for t, i in placed:
        if abs((t - when).total_seconds()) < 20 * 60:
            return False, f"{i['id']} is already placed at {t:%H:%M}"
    day = [1 for t, i in placed if i.get("live") and t.date() == when.astimezone(tz).date()]
    most = int(cfg.get("live_max_per_day", 8))
    if len(day) >= most:
        return False, f"{len(day)} live clips are placed on that day already (the limit is {most})"
    return True, ""


def post_live(cfg: dict, items: list[dict], really: bool, when: dt.datetime | None = None) -> int:
    """Hand the live run's new clip to Upload-Post for `when` (the top of the
    hour), or publish it at once if that time is less than three minutes away or
    already past. Nothing else in the queue is touched. Returns how many clips
    were placed (or would have been, in a trial)."""
    tz = ZoneInfo(cfg["timezone"])
    new = [i for i in items if i.get("live") and i["status"] == "ready" and not i["scheduled_for"]]
    sent = 0
    for i in new:
        now = dt.datetime.now(tz)
        at = when if when and when - now >= dt.timedelta(minutes=3) else None
        ok, why = live_room(cfg, items, when or now)
        if not ok:
            i["status"], i["note"] = "skipped", f"made live but not posted: {why}"
            print(f"NOT POSTED  {i['id']}  ({why})")
            save(items)
            continue
        dress(i, items)
        if not really:
            print(f"would post {'at ' + format(at, '%H:%M') if at else 'now'}  {i['id']}  {i.get('streamer', '')}"
                  f"  -> {', '.join(upload_args(cfg, dict(i, scheduled_for=(at or dt.datetime.now(dt.timezone.utc)).isoformat()))['platforms'])}")
            i["status"], i["note"] = "skipped", "trial: would have been posted live"
            save(items)
            sent += 1
            continue
        if at:
            i["scheduled_for"] = at.isoformat()
            for x in items:                    # send only this clip
                x["_held"] = x is not i
            send(cfg, items, really=True)
            for x in items:
                x.pop("_held", None)
        else:
            post_now(cfg, items, [i["id"]], every_platform=False)
        sent += 1 if i["status"] == "scheduled" else 0
        save(items)
    return sent


def resend(cfg: dict, items: list[dict], ids: list[str]) -> None:
    """Withdraw scheduled clips and schedule them again at the same slot, with the
    platforms and text the config gives today (used after adding a platform)."""
    if os.environ.get("CLIP_DRY_RUN") or len(set(ids)) != len(ids):
        sys.exit("resend blocked during a trial or for duplicate ids")
    api = client()
    now = dt.datetime.now(dt.timezone.utc)
    todo = []
    for cid in ids:
        i = next((i for i in items if i["id"] == cid), None)
        if not i:
            sys.exit(f"error: no clip with id {cid}")
        if (i.get("youtube_release") or delivery.has_success(i) or i["status"] != "scheduled"
                or dt.datetime.fromisoformat(i["scheduled_for"]) <= now):
            print(f"{cid}: left alone (not waiting for a future slot)")
            continue
        if not Path(i["video"]).exists():
            print(f"{cid}: left alone (its video file is gone, so it cannot be sent again)")
            continue
        todo.append(i)
    for i in todo:
        upload_args(cfg, i)
        safe_cancel(api, i)
        clear_cancelled_job(i)
        save(items)
        for other in items:
            other["_held"] = other is not i
        send(cfg, items, really=True)
    for other in items:
        other.pop("_held", None)
    save(items)


PLATFORMS = ("tiktok", "instagram", "youtube", "x", "facebook")
VIEW_KEYS = ("views", "view_count", "video_views", "plays", "play_count", "impressions", "reach")


def _rows(res, item: dict | None = None, profile: str | None = None) -> dict[str, dict]:
    """Read only per-post rows. A profile snapshot in a failed row can contain millions of views."""
    item = item or {}
    expected = set(item.get("expected_platforms") or item.get("platforms") or [])
    results = item.get("results") or {}
    if not expected:
        expected = set(results) | set(item.get("urls") or {})

    def matches(block):
        return (isinstance(block, dict) and not delivery.is_non_public(block)
                and (not profile or block.get("profile_username", profile) == profile)
                and delivery.matches_receipt(item, block))

    rows = res
    if isinstance(res, dict):
        if not matches(res) or not matches(res.get("post", {})):
            return {}
        rows = res.get("platforms", res.get("results", res))
    if isinstance(rows, list):
        entries = [(r.get("platform"), r) for r in rows if isinstance(r, dict)]
    elif isinstance(rows, dict):
        entries = [(rows["platform"], rows)] if "platform" in rows else rows.items()
    else:
        return {}
    found = {}
    for name, row in entries:
        if name not in PLATFORMS or (expected and name not in expected):
            continue
        if not matches(row) or row.get("platform", name) != name:
            continue
        if results and (delivery.is_non_public(results.get(name)) or results[name].get("ok") is not True):
            continue
        if row.get("post_metrics_error"):
            continue
        metrics = row.get("post_metrics", row)
        if isinstance(metrics, dict) and (any(k in metrics for k in VIEW_KEYS)
                                          or delivery.public_url(row.get("post_url"))):
            found.setdefault(name, row)
    return found


def _snapshot(res, rows: dict) -> dict:
    """Retain the provider's identity and dates without copying the profile or other posts."""
    root = res if isinstance(res, dict) else {}
    clocks = ("as_of", "next_refresh_at")
    fields = ("request_id", "profile_username", *clocks)
    saved = {k: root[k] for k in (*fields, "success") if k in root}
    saved["post"] = {k: v for k, v in root.get("post", {}).items() if k in fields}
    platforms = {}
    for name, row in rows.items():
        kept = {k: row[k] for k in ("success", "platform_post_id", "post_metrics_source", *clocks) if k in row}
        if url := delivery.public_url(row.get("post_url")):
            kept["post_url"] = url
        if "post_metrics" in row:
            kept["post_metrics"] = row["post_metrics"]
        else:
            allowed = {*VIEW_KEYS, *insights.ENGAGEMENT_KEYS, "retention", "full_video_watched_rate",
                       "completion_rate", "average_time_watched", "average_view_duration_seconds"}
            kept["post_metrics"] = {k: v for k, v in row.items() if k in allowed}
        platforms[name] = kept
    return {**saved, "platforms": platforms}


GRACE_MINUTES = 6         # how soon after its slot a post is first asked about


def outcome(res: dict, minutes_late: float) -> tuple[str, dict]:
    """Read one status answer without prior observations."""
    return delivery.reconcile({}, res, minutes_late)


def check(cfg: dict, items: list[dict]) -> int:
    """Ask Upload-Post how every post whose slot has passed actually went.

    A clip is marked posted only when at least one platform confirms it. Each
    problem is reported once. Returns how many new problems were found, so the
    caller can fail loudly (the daily run and the after-slot check both do).
    """
    api = client()
    now = dt.datetime.now(dt.timezone.utc)
    checked = problems = waiting = 0
    for i in items:
        if not delivery.needs_check(i):
            continue
        late = (now - dt.datetime.fromisoformat(i["scheduled_for"])).total_seconds() / 60
        if late < GRACE_MINUTES:
            continue
        before = i.get("checked")
        try:
            if i.get("youtube_release"):
                state, rows = youtube_release.check(api, i, cfg.get("profile"), late)
            else:
                get_job = getattr(api, "get_job_status", None)
                lookup = get_job if delivery.job_only(i) and callable(get_job) else api.get_status
                res = lookup(i["request_id"])
                if isinstance(res, dict) and res.get("profile_username", cfg.get("profile")) != cfg.get("profile"):
                    res = {}
                state, rows = delivery.reconcile(i, res, late)
        except Exception as e:                         # a hiccup on their side is not a failed post
            print(f"{i['id']}: could not ask Upload-Post ({str(e)[:120]})")
            waiting += 1
            if late > 90 and i.get("checked") != "late":
                i["checked"] = "late"
                problems += 1
            continue
        checked += 1
        if state == "wait":
            waiting += 1
            continue
        new = before != state
        when = dt.datetime.fromisoformat(i["scheduled_for"]).strftime("%a %d %b %H:%M")
        if state == "ok":
            i["status"] = "posted"
            print(f"{i['id']}  {when}  live on {', '.join(sorted(rows))}")
            continue
        bad = {p: r["error"] or "no reason given" for p, r in rows.items() if not r["ok"]}
        if state == "partial":
            i["status"] = "posted"
            print(f"{i['id']}  {when}  PROBLEM: failed on {', '.join(sorted(bad))}; live on the rest")
        elif state == "failed":
            i["status"], i["error"] = "failed", "; ".join(f"{p}: {e}" for p, e in bad.items())[:300]
            print(f"{i['id']}  {when}  PROBLEM: did not go out on any platform")
        else:
            good = ", ".join(sorted(p for p, r in rows.items() if r["ok"])) or "none"
            print(f"{i['id']}  {when}  PROBLEM: unfinished after {late:.0f} minutes, confirmed on {good}")
        for plat, err in bad.items():
            print(f"        {plat}: {err}")
        problems += 1 if new else 0
    save(items)
    print(f"checked {checked} posts: {problems} with new problems, {waiting} still publishing")
    return problems


def video_views(item: dict) -> int:
    """Exclude impression and reach proxies, including old X counts."""
    total = 0
    for platform, value in item.get("views", {}).items():
        if platform == "x":
            continue
        sample = item.get("insights", {}).get(platform, {}).get("latest", {})
        if sample:
            if sample.get("metric") in insights.VIEW_KEYS:
                total += sample["count"]
        else:
            pair = insights.counter(platform, item.get("metrics", {}).get(platform, {}))
            if pair and pair[0] in insights.VIEW_KEYS:
                total += value
    return total


# Leave headroom under the provider's 100 live analytics requests per 5 minutes.
STATS_BATCH = 80


def _timestamp(value):
    try:
        stamp = dt.datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp
    except (TypeError, ValueError):
        pass
    return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def _analytics_requests(items: list[dict], now: dt.datetime) -> list[tuple[dict, dict]]:
    """Budget by receipt. A native release has its own attempt and refresh clocks."""
    if any(_timestamp(i.get("stats_blocked_until")) > now for i in items):
        return []
    pending = []
    budget = STATS_BATCH
    for i in items:
        if i.get("status") != "posted":
            continue
        young = dt.timedelta(0) <= now - _timestamp(i.get("scheduled_for")) < dt.timedelta(hours=96)
        receipts = [i]
        native = i.get("youtube_release")
        if (isinstance(native, dict) and native.get("video_id")
                and (i.get("results") or {}).get("youtube", {}).get("ok") is True
                and native.get("request_id") not in (i.get("request_id"), i.get("analytics_request_id"))):
            receipts.append(native)
        for receipt in receipts:
            if not receipt.get("request_id"):
                continue
            attempted = _timestamp(receipt.get("stats_attempted_at"))
            if now - attempted < dt.timedelta(minutes=5):
                budget -= 1
                continue
            if young or now - _timestamp(receipt.get("stats_checked_at")) >= dt.timedelta(hours=24):
                pending.append((not young, attempted, i, receipt))
    pending.sort(key=lambda entry: entry[:2])
    return [(i, receipt) for _, _, i, receipt in pending[:max(0, budget)]]


def analytics_due(items: list[dict], now: dt.datetime) -> list[dict]:
    """Prioritize young posts, then rotate through the archive by last attempt."""
    return [i for i, _ in _analytics_requests(items, now)]


def _analytics_rows(res, item: dict, receipt: dict, profile: str) -> dict:
    if receipt is item:
        rows = _rows(res, item, profile)
        if "youtube_release" in item:
            rows.pop("youtube", None)
        return rows
    # The primary job ID has no authority over the separately uploaded Short.
    scope = dict(request_id=receipt["request_id"], platforms=["youtube"], results=item["results"])
    rows = _rows(res, scope, profile)
    row = rows.get("youtube")
    if not row or not isinstance(res, dict):
        return {}
    video = receipt.get("video_id")
    for block in (res, res.get("post", {}), row, row.get("post_metrics", {})):
        if (not isinstance(block, dict) or block.get("profile_username", profile) != profile
                or block.get("platform", "youtube") != "youtube"
                or not delivery.matches_receipt(scope, block) or delivery.is_non_public(block)
                or block.get("platform_post_id", video) != video or block.get("video_id", video) != video
                or (block.get("post_url") and youtube_release.video_id(block["post_url"]) != video)):
            return {}
    return rows


def stats(cfg: dict, items: list[dict]) -> None:
    api = client()
    raw_dir = ROOT / "data" / "stats_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    successes = 0
    due = _analytics_requests(items, now)
    for i, receipt in due:
        if receipt is not i and (not cfg.get("profile") or receipt.get("profile") != cfg["profile"]):
            continue
        receipt["stats_attempted_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        i.pop("stats_blocked_until", None)
        try:
            resolved = i.get("analytics_request_id") if receipt is i else None
            res = api.get_post_analytics(resolved or receipt["request_id"])
        except Exception as e:
            if getattr(e, "status_code", None) == 429:
                wait = getattr(e, "retry_after", None)
                seconds = wait if type(wait) in (int, float) and math.isfinite(wait) else 0
                until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=max(300, min(seconds, 86400)))
                i["stats_blocked_until"] = until.isoformat()
                print(f"{i['id']}: analytics rate limit, deferring the rest of this batch")
                break
            print(f"{i['id']}: analytics unavailable ({type(e).__name__})")
            continue
        rows = _analytics_rows(res, i, receipt, cfg.get("profile"))
        if not rows:
            continue
        before = {p: i.get("insights", {}).get(p, {}).get("latest") for p in rows}
        observed = dt.datetime.now(dt.timezone.utc)
        insights.record(i, rows, now=observed)
        accepted = {}
        for platform, row in rows.items():
            url = delivery.public_url(row.get("post_url"))
            if url and not delivery.public_url(i.get("urls", {}).get(platform)):
                i.setdefault("urls", {})[platform] = url
            latest = i.get("insights", {}).get(platform, {}).get("latest")
            if not latest or latest is before[platform]:
                # A stale or future sample cannot overwrite the freshest metrics.
                continue
            accepted[platform] = row
            if latest.get("metric") in insights.VIEW_KEYS or (platform == "x" and latest.get("metric") == "impressions"):
                i.setdefault("views", {})[platform] = latest["count"]
            m = row.get("post_metrics", row)
            keep = {k: v for k, v in m.items() if type(v) in (int, float) and math.isfinite(v)}
            if keep:
                i.setdefault("metrics", {})[platform] = keep
        if accepted:
            suffix = "" if receipt is i else ".youtube"
            path = raw_dir / f"{i['id']}{suffix}.json"
            path.write_text(json.dumps(_snapshot(res, accepted), indent=1, default=str))
            successes += 1
            receipt["stats_checked_at"] = observed.isoformat(timespec="seconds")
        print(f"{i['id']}  {video_views(i):>8,} video views  {i.get('views', {})}")
    save(items)
    summary = insights.digest(items) + "\n" + commerce.write_ledger(items, ROOT / "data")
    (ROOT / "data" / "clip_performance.txt").write_text(summary + "\n")
    if due and not successes:
        sys.exit("no usable analytics in this run")


def _whole_count(value) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}(?:\.0+)?", value.strip()):
        return int(value.partition(".")[0])
    return None


def growth(cfg: dict) -> None:
    """Append today's follower counts to data/growth.csv and show the change."""
    api = client()
    path = ROOT / "data" / "growth.csv"
    rows = []
    if path.exists():
        rows = [line.split(",") for line in path.read_text().splitlines()[1:] if line]
    today = dt.datetime.now(ZoneInfo(cfg["timezone"])).date().isoformat()
    res = api.get_analytics(cfg["profile"], platforms=list(cfg["platforms"]),
                            page_id=cfg.get("facebook_page_id") or None)
    if (not isinstance(res, dict) or res.get("success", True) is not True
            or res.get("profile_username", cfg["profile"]) != cfg["profile"]):
        sys.exit("no matching profile analytics")
    data = res.get("analytics", res)
    if not isinstance(data, dict):
        sys.exit("missing profile analytics")
    print(f"{'platform':<11} {'followers':>9} {'since last':>15} {'since start':>11} {'views/reach':>11}")
    updated = 0
    for plat in cfg["platforms"]:
        d = data.get(plat) or {}
        followers = _whole_count(d.get("followers")) if isinstance(d, dict) else None
        if followers is None or d.get("success", True) is not True:
            print(f"{plat:<11} {'no data':>9}")
            continue
        reach = next((n for k in ("views", "reach", "impressions") if (n := _whole_count(d.get(k))) is not None), None)
        current = [r for r in rows if r[:2] == [today, plat]]
        if reach is None and current and len(current[-1]) >= 4:
            reach = _whole_count(current[-1][3])
        rows = [r for r in rows if r[:2] != [today, plat]]
        before = sorted(r for r in rows if len(r) >= 3 and r[1] == plat and r[0] < today and r[2].isdigit())
        change = f"{followers - int(before[-1][2]):+,}" if before else "–"
        total = f"{followers - int(before[0][2]):+,}" if before else "–"
        rows.append([today, plat, str(followers), str(reach) if reach is not None else ""])
        shown = f"{reach:,}" if reach is not None else "–"
        print(f"{plat:<11} {followers:>9,} {change:>15} {total:>11} {shown:>11}")
        updated += 1
    if not updated:
        sys.exit("no usable follower counts")
    path.write_text("date,platform,followers,reach\n" + "\n".join(",".join(r) for r in rows) + "\n")


def report(items: list[dict]) -> None:
    """Average views per clip, split every way that can be changed."""
    print(insights.digest(items))
    posted = [i for i in items if i.get("views")]
    if not posted:
        print("no view data yet: post some clips, wait a day, then run `post.py stats` and this again")
        return
    print("Latest play totals across varying destinations. Use timed platform medians above for comparisons.")
    def table(title, key):
        groups: dict[str, list[int]] = {}
        for i in posted:
            groups.setdefault(str(key(i)), []).append(video_views(i))
        print(f"\n{title:<22} {'clips':>5} {'avg views':>10} {'best':>8}")
        for name, v in sorted(groups.items(), key=lambda kv: -sum(kv[1]) / len(kv[1])):
            print(f"{name[:22]:<22} {len(v):>5} {sum(v) / len(v):>10,.0f} {max(v):>8,}")
    table("moment type", lambda i: i.get("kind") or "not judged")
    table("judge rating", lambda i: (f"{i['judge']['overall']}/10" if i.get("judge") else "not judged"))
    table("found by", lambda i: i.get("found_by") or "not recorded")
    table("the day's pick", lambda i: {1: "1st", 2: "2nd", 3: "3rd"}.get(i.get("pick"), "not recorded"))
    table("format", lambda i: i.get("format") or "classic")
    # The opening test (13 Dec): only clips where a move was possible tell anything.
    table("opening test (silent, still start)",
          lambda i: (f"{i['opening_test']}{' (moved)' if i.get('opening_moved') else ''}"
                     if i.get("opening_test") and (i.get("opening_gap") or 0) > 0.5
                     and i.get("opening_motion") is not None and i["opening_motion"] < 1.5
                     else "no silent start / before 13 Dec"))
    table("silence before the first word",
          lambda i: ("not recorded" if i.get("opening_silence") is None else
                     "under 0.5 s" if i["opening_silence"] < 0.5 else
                     "0.5-1.5 s" if i["opening_silence"] < 1.5 else "1.5 s or more"))

    def age(i: dict) -> str:
        """How old the moment was when the clip went out."""
        try:
            hours = (dt.datetime.fromisoformat(i["scheduled_for"])
                     - dt.datetime.fromisoformat(i["happened"])).total_seconds() / 3600
        except (KeyError, TypeError, ValueError):
            return "not recorded"
        return "under 6 h" if hours < 6 else "6 to 12 h" if hours < 12 else "12 to 24 h" if hours < 24 else "over a day"
    table("age when posted", age)
    table("caption style", lambda i: i.get("style", "long"))
    table("Instagram hashtags", lambda i: "none" if i.get("ig_tags") is False else "with tags")
    table("game", lambda i: i.get("game") or "?")
    table("streamer", lambda i: i.get("streamer") or "?")
    table("time slot", lambda i: dt.datetime.fromisoformat(i["scheduled_for"]).strftime("%H:%M"))
    table("clip length", lambda i: "under 20 s" if i.get("seconds", 0) < 20 else "20 s and over")
    plats: dict[str, list[int]] = {}
    for i in posted:
        for p, v in i["views"].items():
            plats.setdefault("X impressions" if p == "x" else p, []).append(v)
    print(f"\n{'platform':<22} {'clips':>5} {'avg views':>10} {'best':>8}")
    for p, v in sorted(plats.items(), key=lambda kv: -sum(kv[1]) / len(kv[1])):
        print(f"{p:<22} {len(v):>5} {sum(v) / len(v):>10,.0f} {max(v):>8,}")
    if len(posted) < 20:
        print(f"\nonly {len(posted)} clips have data; differences this small are mostly luck until about 20")


def show(items: list[dict]) -> None:
    if not items:
        print("the queue is empty")
        return
    print(f"{'id':<6} {'status':<10} {'slot':<17} {'streamer':<14} {'views':>8}  clip")
    for i in items:
        slot = dt.datetime.fromisoformat(i["scheduled_for"]).strftime("%a %d %b %H:%M") if i["scheduled_for"] else "-"
        print(f"{i['id']:<6} {i['status']:<10} {slot:<17} {i.get('streamer', '')[:14]:<14} "
              f"{video_views(i):>8,}  {Path(i['video']).name[:60]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    k = sub.add_parser("plan")
    k.add_argument("--round", action="store_true",
                   help="a round between daily runs: the new clip takes the next free slot")
    sub.add_parser("settle", help="after a round's send: withdraw the older clip from a slot that now has two")
    s = sub.add_parser("send")
    s.add_argument("--yes", action="store_true", help="really post, for this run, even if auto_post is false")
    s.add_argument("--only", help="send just this clip id")
    s.add_argument("-v", "--verbose", action="store_true", help="show the full text for every platform")
    k = sub.add_parser("now", help="publish clips immediately instead of at their slot")
    k.add_argument("ids", nargs="+")
    k = sub.add_parser("resend", help="reschedule waiting clips with today's platform list")
    k.add_argument("ids", nargs="+")
    k = sub.add_parser("skip")
    k.add_argument("id")
    sub.add_parser("live", help="publish the live run's new clip now")
    sub.add_parser("check", help="confirm that every post whose slot has passed went out")
    sub.add_parser("stats")
    sub.add_parser("report")
    sub.add_parser("growth")
    a = ap.parse_args()

    cfg, items = config(), load()
    if a.cmd == "list":
        show(items)
    elif a.cmd == "settle":
        settle(cfg, items, really=bool(cfg.get("auto_post")))
    elif a.cmd == "plan" and a.round:
        placed = plan_round(cfg, items, dt.datetime.now(ZoneInfo(cfg["timezone"])))
        save(items)
        print(f"placed {len(placed)} clips")
        for i in placed:
            print(f"   {i['id']}  {dt.datetime.fromisoformat(i['scheduled_for']):%a %d %b %H:%M}  {i.get('streamer', '')}")
    elif a.cmd == "plan":
        if cfg.get("fresh_first"):
            now = dt.datetime.now(ZoneInfo(cfg["timezone"]))
            placed, changes = plan_fresh(cfg, items, now)
            save(items)
            # Posts already at Upload-Post are only touched when posting is really on.
            apply_changes(cfg, items, changes, really=bool(cfg.get("auto_post")))
        else:
            placed = plan(cfg, items)
        save(items)
        print(f"placed {len(placed)} clips")
        show(items)
    elif a.cmd == "send":
        if a.only:
            if not any(i["id"] == a.only for i in items):
                sys.exit(f"error: no clip with id {a.only}")
            for i in items:          # hold the others back for this run only
                i["_held"] = i["id"] != a.only
        if send(cfg, items, really=bool(cfg.get("auto_post")) or a.yes, verbose=a.verbose):
            sys.exit(1)          # at least one clip could not be handed to Upload-Post
    elif a.cmd == "now":
        post_now(cfg, items, a.ids)
    elif a.cmd == "resend":
        resend(cfg, items, a.ids)
    elif a.cmd == "live":
        post_live(cfg, items, really=bool(cfg.get("auto_post")))
    elif a.cmd == "skip":
        hit = [i for i in items if i["id"] == a.id]
        if not hit:
            sys.exit(f"error: no clip with id {a.id}")
        job = (hit[0].get("response") or {}).get("job_id")
        if delivery.has_success(hit[0]) or os.environ.get("CLIP_DRY_RUN"):
            sys.exit(f"error: {a.id} is already posted; delete it on the platforms themselves")
        if hit[0]["status"] == "scheduled":
            # Already handed to Upload-Post: withdraw it there too, or it still goes out.
            res = safe_cancel(client(), hit[0])
            print(f"withdrawn from Upload-Post: {res.get('message') or res}")
        hit[0]["status"], hit[0]["scheduled_for"] = "skipped", None
        save(items)
        print(f"skipped {a.id}; run `post.py plan` to fill its slot")
    elif a.cmd == "check":
        if check(cfg, items):
            sys.exit(1)
    elif a.cmd == "stats":
        stats(cfg, items)
    elif a.cmd == "report":
        report(items)
    elif a.cmd == "growth":
        growth(cfg)


if __name__ == "__main__":
    main()
