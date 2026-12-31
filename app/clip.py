"""Pick the most engaging segment of a long video — pure Python heuristics.

Scores every second of the video with three cheap signals:
  * audio energy (RMS of the demuxed mono stream) — loudness ≈ talking/impact
  * inter-frame motion — action beats static shots
  * face presence — people on screen hold attention
Smooths the combined score, slides a window of the requested length over it,
and re-encodes the winner with ffmpeg (accurate seek, no keyframe snapping).
"""
import os
import subprocess

import numpy as np

from . import config


def _norm(a):
    a = np.asarray(a, dtype=np.float32)
    if a.size == 0:
        return a
    lo, hi = np.percentile(a, 5), np.percentile(a, 95)
    if hi - lo < 1e-6:
        return np.zeros_like(a)
    return np.clip((a - lo) / (hi - lo), 0.0, 1.0)


def _audio_profile(path, win=1.0):
    """RMS energy per window (s16le mono 16 kHz) → np.array or None."""
    cmd = [
        config.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-i", path, "-vn", "-ac", "1", "-ar", "16000",
        "-f", "s16le", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=240).stdout
    except Exception:  # noqa: BLE001
        return None
    if not raw or len(raw) < 3200:
        return None
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    step = int(16000 * win)
    n = len(x) // step
    if n == 0:
        return None
    rms = np.sqrt((x[: n * step].reshape(n, step) ** 2).mean(axis=1))
    return rms


def _visual_profile(path, win=1.0):
    """Per-window motion + face presence → list of (t, motion, face) or None.

    One ffmpeg pass dumps a small JPEG per window (fast, single decode);
    motion/face run on those thumbnails — no random video seeks.
    """
    import glob
    import tempfile

    import cv2

    from . import config

    ff = config.ffmpeg_exe()
    fps_expr = f"1/{max(win, 0.5):g}"
    with tempfile.TemporaryDirectory(prefix="vis_") as td:
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-i", path,
            "-vf", f"fps={fps_expr},scale=320:-2",
            "-q:v", "6",
            os.path.join(td, "f%04d.jpg"),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=180)
        except Exception:  # noqa: BLE001
            return None
        files = sorted(glob.glob(os.path.join(td, "f*.jpg")))
        if not files:
            return None
        cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
        scores = []
        prev = None
        for i, fp in enumerate(files):
            img = cv2.imread(fp, cv2.IMREAD_GRAYSCALE)
            if img is None:
                continue
            motion = 0.0
            if prev is not None:
                if img.shape != prev.shape:
                    img = cv2.resize(img, (prev.shape[1], prev.shape[0]))
                motion = float(
                    np.abs(img.astype(np.int16) - prev.astype(np.int16)).mean()
                )
            prev = img
            face = 0.0
            bg = cv2.equalizeHist(img)
            faces = cascade.detectMultiScale(
                bg, scaleFactor=1.2, minNeighbors=5, minSize=(24, 24)
            )
            if len(faces):
                face = 1.0
            scores.append((i * win, motion, face))
        return scores or None


def pick_best_clip(video_path, clip_seconds, workdir, progress=None):
    """Cut the most engaging `clip_seconds`-long segment.

    Returns (clip_path_or_None, start_seconds, how) where how is one of
    "short" (input already short enough), "no-signal", "failed", "cut".
    """
    from . import face

    def cb(pct, stage):
        if progress:
            progress(pct, stage)

    info = face.probe_video(video_path)
    dur = float(info.get("duration") or 0.0)
    clip_seconds = int(clip_seconds or 60)
    if dur <= clip_seconds + 15 or dur < clip_seconds:
        return None, 0.0, "short"

    cb(4, "Listening for the best moments…")
    audio = _audio_profile(video_path, win=1.0)
    cb(6, "Watching motion & faces…")
    vis = _visual_profile(video_path, win=1.0)

    n = int(dur)
    if n < clip_seconds:
        return None, 0.0, "short"
    score = np.zeros(n, dtype=np.float32)
    have = False
    if audio is not None:
        m = min(len(audio), n)
        if m:
            score[:m] += 0.6 * _norm(audio[:m])
            have = True
    if vis:
        motion = np.zeros(n, dtype=np.float32)
        face = np.zeros(n, dtype=np.float32)
        for t, mo, fa in vis:
            i = min(max(int(t), 0), n - 1)
            motion[i] = max(motion[i], mo)
            face[i] = max(face[i], fa)
        score += 0.25 * _norm(motion) + 0.15 * face
        have = True
    if not have:
        return None, 0.0, "no-signal"

    # 3-second moving average so one loud clap doesn't dominate
    k = np.ones(3, dtype=np.float32) / 3.0
    score = np.convolve(score, k, mode="same")

    best_s, best_v = 0, -1.0
    for s in range(0, n - clip_seconds + 1):
        v = float(score[s : s + clip_seconds].mean())
        if v > best_v:
            best_s, best_v = s, v

    out = os.path.join(workdir, "best_clip.mp4")
    cmd = [
        config.ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{best_s:.1f}", "-i", video_path, "-t", str(clip_seconds),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
    ]
    if info.get("has_audio"):
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", out]
    cb(8, "Cutting the best clip…")
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception:  # noqa: BLE001
        return None, 0.0, "failed"
    if os.path.exists(out) and os.path.getsize(out) > 4096:
        return out, float(best_s), "cut"
    return None, 0.0, "failed"
