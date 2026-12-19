"""Conservative overlay checks. The optional face check runs inside OpenShorts."""
from __future__ import annotations

import math
import re
import sys
from statistics import median


def reading_trial(hook: str, seconds: float, event: float, history: list[dict]) -> dict:
    """Compare two seconds with time for 20 characters/s and the existing fade.

    Use distinct eligible clips. Never move a cut, change the line, or let a
    longer title cover the payoff. Alternate within similar line lengths.
    """
    size = len(hook)
    if seconds != 2 or not 40 < size <= 62 or not math.isfinite(event):
        return {}
    duration = round(size / 20 + .15, 2)
    if duration + .15 > event:
        return {}
    band = "41-50" if size <= 50 else "51-62"
    arms = [i.get("reading_arm") for i in history if i.get("reading_band") == band
            and i.get("status") not in {"failed", "skipped"}]
    arm = "longer" if arms.count("longer") <= arms.count("standard") else "standard"
    return {"reading_arm": arm, "reading_band": band, "hook_chars": size,
            "hook_seconds": duration if arm == "longer" else seconds}


def cue_trial(detail: str, featured: bool | None, hook: str, seconds: float,
              event: float, history: list[dict]) -> dict:
    """Balance by featured status before slots exist. Retire each pairing in either arm."""
    if (not detail or type(featured) is not bool or seconds != 2 or max(len(detail), len(hook)) > 40
            or not math.isfinite(event) or event < seconds + .15):
        return {}
    stratum = "featured" if featured else "other"
    previous = [i for i in history if i.get("status") not in {"failed", "skipped"}]
    if any(detail in (i.get("cue_candidate"), i.get("hook_rendered")) for i in previous):
        return {}
    arms = [i.get("cue_arm") for i in previous if i.get("cue_stratum") == stratum]
    # Reverse each balanced pair so a run of eligible clips does not mirror the
    # alternating long/short caption rotation. Repair imbalances after skips.
    d, s = arms.count("detail"), arms.count("stakes")
    arm = "detail" if d < s or (d == s and d % 2 == 0) else "stakes"
    return {"cue_arm": arm, "cue_stratum": stratum, "cue_candidate": detail}


def complete_quote(text: str) -> bool:
    """Discard cut-off quotes whole. Trimming a fragment could change the meaning."""
    words = re.findall(r"[\w’']+", text.casefold())
    return bool(words and not re.match(r"^(if|when|because|while|unless)\b[^,!?]+$", text.strip(), re.I)
                and not text.rstrip().endswith(("...", "…", "-", "—", ",", ":", ";"))
                and words[-1] not in {
                    "a", "an", "the", "and", "of", "or", "but", "with", "for", "to", "because", "like",
                    "as", "about", "into", "against", "their", "your", "my", "its", "if", "than", "from",
                })


def corner_box(box, width: int, band: int, top: int) -> tuple[int, int, int, int] | None:
    """Map a normalized source corner to the unblurred band, aligned to 4:2:0 pixels."""
    if not isinstance(box, list) or len(box) != 4 or any(
            type(v) not in (int, float) or not 0 <= v <= 1000 for v in box):
        return None
    y0, x0, y1, x1 = box
    if min(x0, 1000-x1) > 90 or min(y0, 1000-y1) > 110:
        return None
    w, h = int((x1-x0)*width/2000)*2, int((y1-y0)*band/2000)*2
    if not 90 <= w <= width*.31 or not 70 <= h <= min(band*.38, top*.42) or not .85 <= w/h <= 2.15:
        return None
    x, y = math.ceil(x0*width/2000)*2, math.ceil((top + y0*band/1000)/2)*2
    return (x, y, w, h) if x+w <= width and y+h <= top+band else None


def stable_face(boxes: list, w: int, h: int) -> bool:
    """Require a single face, consistently framed in four of five samples."""
    if len(boxes) < 4:
        return False
    cx = [(x + fw/2) / w for x, y, fw, fh in boxes]
    cy = [(y + fh/2) / h for x, y, fw, fh in boxes]
    return (.2 <= median(cx) <= .8 and .2 <= median(cy) <= .8
            and max(cx)-min(cx) < .25 and max(cy)-min(cy) < .25
            and all(.22 <= fh/h <= .86 for x, y, fw, fh in boxes))


def verify_face(video: str, x: int, y: int, w: int, h: int, begin: float, end: float) -> bool:
    """Reuse the backend's installed OpenCV cascade. No model download or network."""
    import cv2
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    cap = cv2.VideoCapture(video)
    boxes = []
    try:
        for sample in range(5):
            cap.set(cv2.CAP_PROP_POS_MSEC, 1000 * (begin + (end - begin) * (sample + .5) / 5))
            success, frame = cap.read()
            if not success:
                return False
            gray = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
            faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(24, 24))
            if len(faces) > 1:
                return False
            boxes.extend(faces)
    finally:
        cap.release()
    return stable_face(boxes, w, h)


def detail_filter(box: tuple, width: int, top: int, begin: float, end: float) -> str:
    """Show a synchronized reaction in the spare top band without covering the game."""
    x, y, w, h = box
    scale = min(width * .57 / w, top * .62 / h, 2.8)
    if scale < 1.35:
        return ""
    target = int(w*scale/2)*2
    return (f"split=2[base][cam];[cam]crop={w}:{h}:{x}:{y},scale={target}:-2:flags=lanczos,"
            "pad=iw+4:ih+4:2:2:white[inset];"
            f"[base][inset]overlay=x=(W-w)/2:y={top}-h-{round(top*.06)}:"
            f"enable='between(t,{begin:.3f},{end:.3f})'")


if __name__ == "__main__":
    # Stream this small helper to the existing backend using python - on stdin.
    print("face" if verify_face(sys.argv[1], *map(int, sys.argv[2:6]), *map(float, sys.argv[6:8])) else "skip")
