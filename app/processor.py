"""End-to-end video pipeline: 1:1 crop, Hindi overlays, English subs, export."""
import json
import os
import re
import subprocess

from . import config, face, groq_client, jobs, overlays, subtitles, textgen

FFMPEG = config.ffmpeg_exe()


def _parse_intervals(raw):
    """Parse '5-8,20.5-25' into [(5.0, 8.0), (20.5, 25.0)]."""
    out = []
    for part in re.split(r"[,\s]+", (raw or "").strip()):
        if not part:
            continue
        m = re.match(r"^(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)$", part)
        if not m:
            continue
        a, b = float(m.group(1)), float(m.group(2))
        if b > a:
            out.append((a, b))
    return out


def _merge_intervals(intervals):
    """Sort and merge overlapping/adjacent (a, b) spans."""
    items = sorted((float(a), float(b)) for a, b in intervals if b > a)
    merged = []
    for a, b in items:
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _random_mutes(duration, count=3, seed=None):
    """Random short spans inside [0, duration] for auto-mute."""
    import random

    if duration < 8:
        return []
    rng = random.Random(seed)
    spans = []
    edge = 1.0
    for _ in range(int(count)):
        length = rng.uniform(1.5, 3.0)
        lo, hi = edge, duration - length - edge
        if hi <= lo:
            break
        for _try in range(24):
            start = rng.uniform(lo, hi)
            end = start + length
            if all(end + 0.6 < a or start - 0.6 > b for a, b in spans):
                spans.append((start, end))
                break
    return spans


def _run_ffmpeg(cmd, duration, on_progress, cwd=None):
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    stderr_tail = []
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                us = int(line.split("=")[1])
                if duration > 0:
                    pct = 70 + min(1.0, (us / 1e6) / duration) * 30
                    on_progress(int(pct), "Encoding video…")
            except ValueError:
                pass
        elif line.startswith("progress=end"):
            on_progress(99, "Finalising…")
    _, err = proc.communicate()
    if proc.returncode != 0:
        tail = "\n".join((err or "").strip().splitlines()[-15:])
        raise RuntimeError(f"ffmpeg failed:\n{tail}")
    return err


def _extract_audio(video_path, out_path):
    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", "48k", out_path,
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="ignore")
    return out_path


def process(job_id, video_path, settings, title=""):
    """Run the full pipeline for a job. Mutates job status via jobs.update.

    *title* is the source video's title (from the downloader) — used for the
    smart template copy when no AI key is configured.
    """
    workdir = os.path.dirname(video_path)
    out_path = os.path.join(workdir, "output.mp4")

    def progress(pct, stage):
        jobs.update(job_id, progress=int(pct), stage=stage)

    mute_raw = settings.get("mute_raw", "")

    # ------------------------------------------------- 0. best clip pick
    clip_len = int(settings.get("clip_length") or 60)
    if settings.get("clip_pick"):
        progress(3, "Finding the most engaging clip segment…")
        from . import clip as clipmod

        picked, start, how = clipmod.pick_best_clip(
            video_path, clip_len, workdir, progress=None
        )
        if picked:
            video_path = picked
            # shift user mute intervals into the clip's timeline
            shifted = []
            for a, b in _parse_intervals(mute_raw):
                na, nb = a - start, b - start
                if nb > 0 and na < clip_len:
                    na, nb = max(0.0, na), min(float(clip_len), nb)
                    if nb > na:
                        shifted.append((na, nb))
            mute_raw = ", ".join(f"{a:g}-{b:g}" for a, b in shifted)
            progress(8, "Best clip selected — locating the speaker…")
        else:
            progress(4, "Analysing video & locating the speaker…")
    else:
        progress(3, "Analysing video & locating the speaker…")

    # ---------------------------------------------------------- 1. geometry
    smart = None
    crop = None
    if settings.get("smart_crop"):
        try:
            smart = face.smart_crops(
                video_path, settings["output_width"], settings["output_height"]
            )
            if len({(s["x"], s["y"]) for s in smart["segments"]}) == 1:
                smart = None  # one static position — plain crop is faster
        except Exception:  # noqa: BLE001
            smart = None
    if smart is None:
        crop = face.square_crop(
            video_path, settings["output_width"], settings["output_height"]
        )
    info = (smart or crop)["info"]
    duration = info["duration"]

    # --------------------------------------------------- 1b. auto-mute
    mute_list = _merge_intervals(_parse_intervals(mute_raw))
    if settings.get("auto_mute") and info["has_audio"]:
        n_rand = 3 if clip_len >= 30 else 2
        if not settings.get("clip_pick"):
            n_rand = 3
        random_spans = _random_mutes(duration, count=n_rand)
        if random_spans:
            mute_list = _merge_intervals(mute_list + random_spans)
            mute_raw = ", ".join(f"{a:g}-{b:g}" for a, b in mute_list)

    # ---------------------------------------------------------- 2. audio
    transcript = ""
    cues = []
    if settings["subtitles_enabled"] and not groq_client.is_configured():
        jobs.update(
            job_id,
            warning="English subtitles skipped: set GROQ_API_KEY to enable Whisper transcription.",
        )
    if settings["subtitles_enabled"] and info["has_audio"] and groq_client.is_configured():
        progress(10, "Extracting audio for English subtitles…")
        try:
            audio = _extract_audio(video_path, os.path.join(workdir, "audio.mp3"))
            progress(15, "Transcribing audio (English) with Groq Whisper…")
            verbose = groq_client.transcribe(
                audio,
                language=config.WHISPER_LANGUAGE_CODES.get(settings["subtitle_language"]),
            )
            transcript = " ".join(
                str(s.get("text", "")).strip() for s in verbose.get("segments", [])
            )
            cues = subtitles.segments_to_cues(verbose)
        except Exception as exc:  # noqa: BLE001 - keep the video exporting
            jobs.update(job_id, warning=f"Subtitles skipped: {exc}")
            cues, transcript = [], ""

    # ---------------------------------------------------------- 3. copy
    progress(35, "Generating header, footer & caption…")
    if not title:
        job = jobs.get(job_id) or {}
        fn = str(job.get("filename") or "")
        if fn and not fn.lower().startswith(("http://", "https://")):
            title = os.path.splitext(os.path.basename(fn))[0]
    texts = textgen.generate_texts(
        transcript,
        clip_title=title,
        languages={
            "header": settings["header_language"],
            "footer": settings["footer_language"],
            "caption": settings["caption_language"],
        },
    )
    textgen.save_caption(os.path.join(workdir, "caption.txt"), texts)

    # ---------------------------------------------------------- 4. overlays
    progress(45, "Rendering static Hindi overlays…")
    header_png = footer_png = None
    footer_h = 0
    if (settings["header_enabled"] or settings["footer_enabled"]) and not settings["auto_generate_overlays"]:
        jobs.update(
            job_id,
            warning=(jobs.get(job_id).get("warning") or "")
            + " Manual overlay text is not supported yet — overlays skipped.",
        )
    if settings["header_enabled"] and settings["auto_generate_overlays"]:
        himg = overlays.render_header(texts["header"], settings["output_width"])
        header_png = os.path.join(workdir, "header.png")
        himg.save(header_png)
    if settings["footer_enabled"] and settings["auto_generate_overlays"]:
        fimg = overlays.render_footer(texts["footer"], settings["output_width"])
        footer_png = os.path.join(workdir, "footer.png")
        fimg.save(footer_png)
        footer_h = fimg.height

    # ---------------------------------------------------------- 5. subtitles
    ass_path = None
    if cues:
        progress(55, "Building English subtitles…")
        ass_path = subtitles.build_ass(
            cues,
            os.path.join(workdir, "subtitles.ass"),
            footer_height=footer_h,
            play_w=settings["output_width"],
            play_h=settings["output_height"],
        )

    # ---------------------------------------------------------- 6. encode
    progress(60, "Cropping to 1:1 and encoding 1080×1080 MP4…")
    # when mirroring, detect burned-in text so captions/logos stay readable
    mirror_on = bool(settings.get("mirror"))
    protect_png = None
    if mirror_on:
        progress(58, "Detecting on-screen text to protect while mirroring…")
        try:
            from . import textprotect

            protect_png = textprotect.build_text_protect_mask(
                video_path, os.path.join(workdir, "text_mask.png")
            )
        except Exception:  # noqa: BLE001
            protect_png = None

    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats", "-i", video_path]
    # input indices: 0=video, optional 1=protect mask, then header/footer
    if mirror_on and protect_png:
        cmd += ["-i", protect_png]
    for p in (header_png, footer_png):
        if p:
            cmd += ["-i", p]

    in_idx = 1
    mask_idx = None
    if mirror_on and protect_png:
        mask_idx = in_idx
        in_idx += 1
    header_idx = None
    if header_png:
        header_idx = in_idx
        in_idx += 1
    footer_idx = None
    if footer_png:
        footer_idx = in_idx
        in_idx += 1

    f = []
    if smart:
        # trim + per-scene crop each segment, then join back into one stream
        segs = smart["segments"]
        for i, sg in enumerate(segs):
            f.append(
                f"[0:v]trim=start={sg['start']:.3f}:end={sg['end']:.3f},"
                f"setpts=PTS-STARTPTS,"
                f"crop={smart['crop_w']}:{smart['crop_h']}:{sg['x']}:{sg['y']}[vs{i}]"
            )
        joined = "".join(f"[vs{i}]" for i in range(len(segs)))
        f.append(f"{joined}concat=n={len(segs)}:v=1:a=0[vc]")
        tail = f"[vc]scale={settings['output_width']}:{settings['output_height']}:flags=bicubic"
        f.append(tail + "[vbase]")
    else:
        tail = (
            f"[0:v]crop={crop['crop_w']}:{crop['crop_h']}:{crop['x']}:{crop['y']},"
            f"scale={settings['output_width']}:{settings['output_height']}:flags=bicubic"
        )
        f.append(tail + "[vbase]")

    if mirror_on:
        if mask_idx is not None:
            # flip everything; paste original pixels only where text was detected
            f.append("[vbase]split=2[mflip][mkeep]")
            f.append("[mflip]hflip[mflipped]")
            f.append("[mkeep]format=rgba[mrgba]")
            f.append(
                f"[{mask_idx}:v]format=gray,"
                f"scale={settings['output_width']}:{settings['output_height']}:"
                f"flags=neighbor[mgray]"
            )
            f.append("[mrgba][mgray]alphamerge[ma]")
            f.append("[mflipped][ma]overlay=0:0[v0]")
        else:
            f.append("[vbase]hflip[v0]")
    else:
        f.append("[vbase]null[v0]")

    last = "v0"
    if header_idx is not None:
        f.append(f"[{last}][{header_idx}:v]overlay=0:0[vh]")
        last = "vh"
    if footer_idx is not None:
        f.append(f"[{last}][{footer_idx}:v]overlay=0:H-h[vf]")
        last = "vf"
    if ass_path:
        # run with cwd=workdir so the ass path needs no Windows drive-colon escaping
        f.append(f"[{last}]ass='{os.path.basename(ass_path)}'[vout]")
        last = "vout"
    else:
        f.append(f"[{last}]null[vout]")

    if info["has_audio"]:
        audio_filters = []
        for a, b in mute_list:
            audio_filters.append(
                f"volume=enable='between(t,{a},{b})':volume=0"
            )
        audio_filters.append("anull")
        f.append(f"[0:a]{','.join(audio_filters)}[aout]")

    cmd += ["-filter_complex", ";".join(f), "-map", "[vout]"]
    if info["has_audio"]:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v", "libx264", "-preset", config.ENCODE_PRESET, "-crf", str(settings.get("crf", 18)),
        "-pix_fmt", "yuv420p", "-r", f"{info['fps']:.3f}",
        "-movflags", "+faststart", out_path,
    ]

    _run_ffmpeg(cmd, duration, progress, cwd=workdir)

    progress(100, "Done")
    return {
        "output": out_path,
        "caption": texts["caption"],
        "hashtags_hindi": texts["hashtags_hindi"],
        "hashtags_english": texts["hashtags_english"],
        "header": texts["header"],
        "footer": texts["footer"],
        "subtitles": len(cues),
        "resolution": f"{settings['output_width']}×{settings['output_height']}",
        "duration": round(duration, 2),
        "ai_source": texts["source"],
    }


def run_job(job_id, video_path, settings, url=None, cookies_path=None):
    try:
        jobs.update(job_id, status="running")
        meta = {}
        if not video_path and url:
            from . import downloader

            workdir = os.path.join(config.UPLOAD_DIR, job_id)
            os.makedirs(workdir, exist_ok=True)

            def dl_progress(pct, stage):
                jobs.update(job_id, progress=int(pct), stage=stage)

            video_path = downloader.download(
                url, workdir, progress=dl_progress,
                cookies_path=cookies_path, meta=meta,
            )
        result = process(job_id, video_path, settings, title=meta.get("title", ""))
        jobs.update(job_id, status="done", result=result, progress=100, stage="Done")
    except Exception as exc:  # noqa: BLE001
        jobs.update(job_id, status="error", error=str(exc), stage="Failed")
    finally:
        # never keep the user's session cookies around after the job
        if cookies_path:
            try:
                os.remove(cookies_path)
            except OSError:
                pass
