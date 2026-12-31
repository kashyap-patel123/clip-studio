"""Detect burned-in on-screen text so mirror can flip the picture but keep
captions, credit banners and channel logos readable."""
import os

import cv2
import numpy as np


def build_text_protect_mask(video_path, out_png, samples=12):
    """Write a white-on-black PNG mask of static burned-in text/logo regions.

    Strategy: overlays (lower-third, channel bug) barely change across frames
    while the scene moves; glyphs/logos have strong local edges. Solid colour
    fills need no protection — mirroring a flat colour looks identical.

    Returns the mask path, or None if nothing text-like was found / failed.
    White = keep original pixels (do not mirror); black = allow mirror.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None
    try:
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        duration = frames / fps if fps and frames else 0.0
        if duration <= 0:
            return None
        ok, first = cap.read()
        if not ok:
            return None
        h, w = first.shape[:2]
        grabs = [first]
        for t in np.linspace(0.05, 0.95, max(2, samples - 1)) * duration:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ok, fr = cap.read()
            if ok and fr is not None and fr.size:
                if fr.shape[0] != h or fr.shape[1] != w:
                    fr = cv2.resize(fr, (w, h))
                grabs.append(fr)
    finally:
        cap.release()

    if len(grabs) < 2:
        return None

    stack = np.stack([g.astype(np.float32) for g in grabs])  # N,H,W,3
    temporal_std = stack.std(axis=0).mean(axis=2)  # H,W

    edge_max = np.zeros((h, w), dtype=np.uint8)
    k3 = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    for fr in grabs:
        gray = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
        grad = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, k3)
        edge_max = np.maximum(edge_max, grad)

    # blur spreads thin glyph/logo strokes into fillable blobs
    density = cv2.blur(edge_max, (23, 23))

    # overlays live in the lower third (credits/lower-thirds) and top corners
    # (channel bugs); mid-frame is scene and must flip freely
    zones = np.zeros((h, w), dtype=bool)
    zones[int(h * 0.70) :, :] = True
    zones[: int(h * 0.32), : int(w * 0.34)] = True
    zones[: int(h * 0.32), int(w * 0.66) :] = True

    static = temporal_std < 5.0
    structured = density > 12.0
    mask = (static & structured & zones).astype(np.uint8) * 255

    # close glyph gaps, then pad for antialiasing
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k3, iterations=2)
    mask = cv2.dilate(
        mask, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)), iterations=1
    )

    # drop speckles: keep components that cover a plausible overlay area
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    cleaned = np.zeros_like(mask)
    min_area = max(400, int(w * h * 0.004))  # ~0.4% of frame
    for i in range(1, n):
        area = stats[i, cv2.CC_STAT_AREA]
        if area >= min_area:
            cleaned[labels == i] = 255
    mask = cleaned

    if int(mask.sum()) == 0:
        return None
    # if we protected almost everything, detection is too greedy — bail out
    if float(mask.mean()) > 200:
        return None

    os.makedirs(os.path.dirname(out_png) or ".", exist_ok=True)
    if not cv2.imwrite(out_png, mask):
        return None
    return out_png if os.path.exists(out_png) else None
