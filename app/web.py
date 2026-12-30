import os
import re

import requests
from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    request,
    send_file,
)

from . import config, downloader, jobs, processor

bp = Blueprint("main", __name__)


def _settings_from_form(form):
    s = dict(config.DEFAULT_SETTINGS)
    s["header_enabled"] = form.get("header_enabled") == "on"
    s["footer_enabled"] = form.get("footer_enabled") == "on"
    s["subtitles_enabled"] = form.get("subtitles_enabled") == "on"
    s["auto_generate_overlays"] = form.get("auto_generate_overlays") == "on"
    s["mirror"] = form.get("mirror") == "on"
    s["clip_pick"] = form.get("clip_pick") == "on"
    s["smart_crop"] = form.get("smart_crop") == "on"
    try:
        s["clip_length"] = max(15, min(600, int(form.get("clip_length") or 60)))
    except (TypeError, ValueError):
        s["clip_length"] = 60
    for key in ("header_language", "footer_language", "subtitle_language", "caption_language"):
        val = form.get(key)
        if val in config.SUPPORTED_LANGUAGES:
            s[key] = val
    s["mute_raw"] = form.get("mute_intervals", "").strip()
    s["mute_intervals"] = processor._parse_intervals(s["mute_raw"])
    return s


@bp.route("/")
def index():
    return render_template(
        "index.html",
        settings=config.DEFAULT_SETTINGS,
        languages=config.SUPPORTED_LANGUAGES,
        groq_configured=bool(config.GROQ_API_KEY),
    )


@bp.route("/api/process", methods=["POST"])
def api_process():
    file = request.files.get("video")
    url = (request.form.get("video_url") or "").strip()
    has_file = bool(file and file.filename)

    if not has_file and not url:
        return jsonify(error="Choose a video file or paste a video link."), 400

    settings = _settings_from_form(request.form)
    video_path = None
    label = url

    if has_file:
        ext = os.path.splitext(file.filename)[1].lower() or ".mp4"
        if ext not in {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".3gp"}:
            return jsonify(error=f"Unsupported file type: {ext}"), 400
        label = file.filename
        job = jobs.create({"filename": label, "settings": settings})
        job_dir = os.path.join(config.UPLOAD_DIR, job["id"])
        os.makedirs(job_dir, exist_ok=True)
        video_path = os.path.join(job_dir, "input" + ext)
        file.save(video_path)
    else:
        try:
            url = downloader.validate_url(url)
        except downloader.DownloadError as exc:
            return jsonify(error=str(exc)), 400
        label = re.sub(r"[^A-Za-z0-9]+", "_", url.split("//", 1)[-1])[:60] or "link"
        job = jobs.create({"filename": label, "settings": settings, "source_url": url})
        job_dir = os.path.join(config.UPLOAD_DIR, job["id"])
        os.makedirs(job_dir, exist_ok=True)

    jobs.start(
        job["id"],
        processor.run_job,
        video_path,
        settings,
        url if not has_file else None,
        _save_cookies(request, job_dir),
    )
    return jsonify(job_id=job["id"])


def _save_cookies(request, job_dir):
    """Optional Netscape cookies.txt from the user's browser (link downloads)."""
    cookies = request.files.get("cookies")
    if not cookies or not cookies.filename:
        return None
    if not cookies.filename.lower().endswith(".txt"):
        return None
    path = os.path.join(job_dir, "cookies.txt")
    cookies.save(path)
    return path


def _yt_probe(url, timeout=20):
    """Ask YouTube what it thinks of us from this server's IP (no download)."""
    import yt_dlp

    class _Quiet:
        def debug(self, *a, **k):
            pass

        info = warning = error = debug

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": timeout,
        "retries": 0,
        "noplaylist": True,
        "logger": _Quiet(),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        title = str(info.get("title") or "")[:70]
        return f"OK — {title}"
    except Exception as exc:  # noqa: BLE001
        return f"FAIL — {str(exc)[:350]}"


@bp.route("/api/diag")
def api_diag():
    """Health probe: what YouTube/mirrors look like FROM THIS SERVER."""
    out = {
        "groq_key": bool(config.GROQ_API_KEY),
        "proxy": config.PROXY_URL or None,
        "savenow_key": bool(config.SAVENOW_API_KEY),
        "ffmpeg_exists": bool(config.ffmpeg_exe()),
    }
    try:
        import yt_dlp

        out["yt_dlp"] = yt_dlp.version.__version__
        out["youtube_public"] = _yt_probe(
            "https://www.youtube.com/watch?v=jNQXAC9IVRw"
        )
        out["youtube_geo_IN"] = _yt_probe(
            "https://www.youtube.com/watch?v=knyPiQXfFEs"
        )
    except Exception as exc:  # noqa: BLE001
        out["yt_dlp"] = f"ERR {exc}"

    mirrors = {}
    for inst in downloader._invidious_instances()[:8]:
        try:
            r = requests.get(
                f"{inst}/api/v1/videos/jNQXAC9IVRw",
                timeout=8,
                proxies=downloader._proxies(),
            )
            mirrors[inst] = r.status_code
        except Exception as exc:  # noqa: BLE001
            mirrors[inst] = type(exc).__name__
    out["mirrors"] = mirrors

    # cobalt tunnel instances — POST only returns a URL (no download), so this
    # is cheap and shows which tunnels are alive from this server
    cobalt = {}
    for api in downloader._cobalt_instances()[:5]:
        try:
            r = requests.post(
                api + "/",
                json={
                    "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "videoQuality": "1080",
                    "downloadMode": "auto",
                    "alwaysProxy": True,
                },
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": downloader._UA,
                },
                timeout=(8, 15),
                proxies=downloader._proxies(),
            )
            j = r.json()
            cobalt[api] = str(j.get("status") or j.get("error") or r.status_code)[:80]
        except Exception as exc:  # noqa: BLE001
            cobalt[api] = type(exc).__name__
    out["cobalt"] = cobalt
    return jsonify(out)


@bp.route("/api/status/<job_id>")
def api_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="Unknown job"), 404
    return jsonify(
        id=job["id"],
        status=job["status"],
        stage=job["stage"],
        progress=job["progress"],
        error=job["error"],
        warning=job.get("warning"),
        result=job["result"],
    )


@bp.route("/api/status/<job_id>/stream")
def stream(job_id):
    job = jobs.get(job_id)
    if not job or not job.get("result") or not os.path.exists(job["result"]["output"]):
        return jsonify(error="No output available"), 404
    return send_file(job["result"]["output"], mimetype="video/mp4")


@bp.route("/download/<job_id>")
def download(job_id):
    job = jobs.get(job_id)
    if not job or not job.get("result"):
        return jsonify(error="No output available"), 404
    path = job["result"]["output"]
    if not os.path.exists(path):
        return jsonify(error="Output file missing"), 404
    name = os.path.splitext(job.get("filename", "video"))[0]
    return send_file(path, as_attachment=True, download_name=f"{name}_1x1_1080.mp4")
