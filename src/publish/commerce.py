"""Publishing boundaries and a private ledger. No campaign or payment API calls."""
from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path

import yaml

if __package__:
    from . import delivery
else:
    import delivery


def _confirmed(item: dict, platform: str) -> bool:
    targets = item.get("expected_platforms") or item.get("platforms")
    if platform not in delivery.PLATFORMS or targets and platform not in targets:
        return False
    result = item.get("results", {}).get(platform)
    if result is not None:
        return isinstance(result, dict) and result.get("ok") is True and not delivery.is_non_public(result)
    # Before per-destination receipts, the queue stored only the public link.
    return bool(delivery.public_url(item.get("urls", {}).get(platform)))


def check_organic(cfg: dict, item: dict, config_dir: Path) -> None:
    """Organic posting approval does not authorize paid work or other campaigns."""
    if (item.get("campaign") != "general" or any(item.get(key) for key in
            ("sponsored", "paid_partnership", "brand_content_toggle", "campaign_id",
             "commercial", "paid", "affiliate_url", "sponsor_id"))):
        raise ValueError("commercial post blocked: rights, disclosure and settlement not enabled")
    template = yaml.safe_load((config_dir / "campaigns/general.yaml").read_text())
    if (template.get("slug") != "general"
            or any(value != 0 for value in template["payout"].values())
            or template["payout"].get("rate_per_1k_usd") != 0):
        raise ValueError("the organic template must have a zero rate")
    if set(cfg.get("platforms", [])) - set(template.get("platforms_allowed", [])):
        raise ValueError("destination outside the organic template")
    if item.get("screening_passed") is not True or not item.get("judge"):
        raise ValueError("no positive screening record")
    if not str(item.get("permission") or "").strip():
        raise ValueError("missing source record")
    people = yaml.safe_load((config_dir / "streamers.yaml").read_text()) or {}
    denied = {str(n).casefold().lstrip("@") for n in cfg.get("skip_channels", [])}
    for s in people.get("streamers", []):
        if s.get("status") == "declined":
            denied.update(str(s[key]).casefold().lstrip("@") for key in ("name", "twitch", "youtube") if s.get(key))
    names = [item.get("streamer"), *(item.get("broadcast_sources") or [])]
    if not names[0] or any(str(n).casefold().lstrip("@") in denied for n in names):
        raise ValueError("blocked or missing source")


def write_ledger(items: list[dict], directory: Path) -> str:
    """Rebuild, never increment, from delivery facts and confirmed receipt entries.

    For future authorized integrations, private settlements.jsonl has one event
    per transaction: event_id, clip_id, platform, state=settled or refunded,
    net_usd (positive, after fees). Do not infer cash from views. No external
    sink is enabled. A refund must have a distinct transaction reference.
    """
    delivered = {(i["id"], p): i for i in items if i["status"] == "posted"
                 for p in sorted(set(i.get("urls", {})) | set(i.get("results", {})))
                 if _confirmed(i, p)}
    path = directory / "settlements.jsonl"
    totals, seen = {}, set()
    invalid = 0
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                entry = json.loads(line, parse_float=Decimal)
                key = entry["clip_id"], entry["platform"]
                ref = entry["event_id"]
                if not isinstance(ref, str) or not ref.strip() or key not in delivered:
                    raise ValueError
                if ref in seen:
                    continue
                sign = {"settled": 1, "refunded": -1}[entry["state"]]
                amount = Decimal(str(entry["net_usd"]))
                if not amount.is_finite() or amount < 0 or amount > 10**9:
                    raise ValueError
                totals[key] = totals.get(key, Decimal(0)) + sign * amount
                seen.add(ref)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                invalid += 1
    out = directory / "clip_earnings.csv"
    tmp = out.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["clip", "platform", "slot", "confirmed_at", "commercial_status",
                         "source_record", "metric", "count", "recorded_net_usd"])
        for (cid, p), item in sorted(delivered.items()):
            latest = item.get("insights", {}).get(p, {}).get("latest", {})
            confirmed = item.get("results", {}).get(p, {}).get("confirmed_at", "")
            note = str(item.get("permission") or "").strip()
            record = ("owner auto-approval" if note.lower().startswith("auto-approved")
                      else "note on file" if note else "missing")
            writer.writerow([cid, p, item.get("scheduled_for"), confirmed,
                             "organic" if item.get("campaign") == "general" else "unverified", record,
                             latest.get("metric", ""), latest.get("count", ""), totals.get((cid, p), 0)])
    tmp.replace(out)
    return (f"Recorded cash after refunds: USD {sum(totals.values(), Decimal(0)):.2f} "
            f"({len(seen)} confirmed events, {invalid} invalid). "
            "General posts pay zero. External earnings are unknown until imported.")
