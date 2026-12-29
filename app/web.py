import os
import re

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
