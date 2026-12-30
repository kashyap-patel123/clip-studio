"""Face-aware square cropping: keep the speaker centred, never distort."""
import cv2
import numpy as np

_CASCADE = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
)


def probe_video(path):
    """Return dict(width, height, fps, duration, has_audio, frame_count)."""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video: {path}")
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    cap.release()
    duration = frames / fps if fps and frames else 0.0
    has_audio = _has_audio_stream(path)
    return {
        "width": width,
        "height": height,
        "fps": fps,
        "duration": duration,
        "frame_count": frames,
        "has_audio": has_audio,
    }


def _has_audio_stream(path):
    import subprocess

    from . import config

    ff = config.ffmpeg_exe()
    proc = subprocess.run(
        [ff, "-hide_banner", "-i", path],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    return "Audio:" in (proc.stderr or "")


def detect_speaker_center(path, samples=12):
    """Average face centre (0..1 normalised) across sampled frames."""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return 0.5, 0.5
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    duration = (frames / fps) if frames and fps else 0.0

    times = np.linspace(0.05, 0.95, samples) * duration if duration > 0 else [0.0]
    centres, weights = [], []
    for t in times:
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000.0)
        ok, frame = cap.read()
        if not ok:
            continue
        h, w = frame.shape[:2]
        scale = 480.0 / max(w, 1)
        if scale < 1.0:
            small = cv2.resize(frame, (int(w * scale), int(h * scale)))
        else:
            small = frame
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        faces = _CASCADE.detectMultiScale(
            gray, scaleFactor=1.15, minNeighbors=5, minSize=(36, 36)
        )
        if len(faces) == 0:
            continue
        x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
        centres.append(((x + fw / 2.0) / small.shape[1], (y + fh / 2.0) / small.shape[0]))
        weights.append(float(fw * fh))
    cap.release()

    if not centres:
        return 0.5, 0.5
    centres = np.array(centres)
    weights = np.array(weights, dtype=float)
    weights /= weights.sum()
    cx = float((centres[:, 0] * weights).sum())
    cy = float((centres[:, 1] * weights).sum())
    # keep a little headroom above the face so the speaker stays in frame
    return min(max(cx, 0.0), 1.0), min(max(cy, 0.0), 1.0)


def square_crop(video_path, out_w=1080, out_h=1080):
    """Compute crop size/offset (never stretched) centred on the speaker.

    Returns dict(crop_w, crop_h, x, y, scale_filter)
    """
    info = probe_video(video_path)
    w, h = info["width"], info["height"]
    side = min(w, h)

    cx_n, cy_n = detect_speaker_center(video_path)

    if w >= h:                       # landscape -> crop left/right
        x = int(round(cx_n * w - side / 2.0))
        x = max(0, min(x, w - side))
        y = 0
    else:                            # portrait -> crop top/bottom
        y = int(round(cy_n * h - side / 2.0))
        y = max(0, min(y, h - side))
        x = 0

    return {
        "width": w,
        "height": h,
        "crop_w": side,
        "crop_h": side,
        "x": x,
        "y": y,
        "out_w": out_w,
        "out_h": out_h,
        "info": info,
    }


def smart_crops(video_path, out_w=1080, out_h=1080, segment=4.0):
    """Per-segment speaker-centred crop positions ("crop moments").

    Splits the video into `segment`-second chunks, locates the face in each,
    and returns a matching list of trim/crop windows so the encode can follow
    the speaker scene by scene instead of using one static crop.

    Returns dict(crop_w, crop_h, segments=[{start,end,x,y}], info, ...).
    Falls back to (0.5, 0.5) centres where no face is found.
    """
    info = probe_video(video_path)
    w, h = info["width"], info["height"]
    side = min(w, h)
    dur = float(info["duration"] or 0.0)
    if dur <= 0:
        raise RuntimeError(f"Cannot probe video: {video_path}")

    n = max(1, min(int(dur / max(segment, 1.0)) or 1, 40))
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video: {video_path}")

    segs = []
    try:
        for i in range(n):
            t0 = dur * i / n
            t1 = dur * (i + 1) / n
            centres = []
            for frac in (0.25, 0.75):
                t = t0 + (t1 - t0) * frac
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ok, frame = cap.read()
                if not ok:
                    continue
                fh, fw = frame.shape[:2]
                scale = 480.0 / max(fw, 1)
                if scale < 1.0:
                    small = cv2.resize(frame, (int(fw * scale), int(fh * scale)))
                else:
                    small = frame
                gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
                faces = _CASCADE.detectMultiScale(
                    gray, scaleFactor=1.15, minNeighbors=5, minSize=(36, 36)
                )
                if len(faces):
                    x, y, fw_, fh_ = max(faces, key=lambda f: f[2] * f[3])
                    centres.append(
                        (
                            (x + fw_ / 2.0) / small.shape[1],
                            (y + fh_ / 2.0) / small.shape[0],
                        )
                    )
            if centres:
                cx = float(np.mean([c[0] for c in centres]))
                cy = float(np.mean([c[1] for c in centres]))
            elif segs:
                cx, cy = segs[-1]["cx_n"], segs[-1]["cy_n"]
            else:
                cx, cy = 0.5, 0.5

            if w >= h:
                x = int(round(cx * w - side / 2.0))
                x = max(0, min(x, w - side))
                y = 0
            else:
                y = int(round(cy * h - side / 2.0))
                y = max(0, min(y, h - side))
                x = 0
            segs.append(
                {
                    "start": round(t0, 3),
                    "end": round(t1, 3),
                    "x": x,
                    "y": y,
                    "cx_n": cx,
                    "cy_n": cy,
                }
            )
    finally:
        cap.release()

    return {
        "width": w,
        "height": h,
        "crop_w": side,
        "crop_h": side,
        "segments": segs,
        "out_w": out_w,
        "out_h": out_h,
        "info": info,
    }
