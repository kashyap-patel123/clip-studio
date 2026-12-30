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


@bp.route("/api/probe")
def api_probe():
    """Deep probe of every candidate tunnel FROM THIS SERVER (no file downloads).

    Returns raw status/snippets so we can see exactly which services are
    alive from this egress and what their APIs currently return.
    """
    import time
    from urllib.parse import quote as _quote

    TEST = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    px = downloader._proxies()
    UA = downloader._UA
    out = {}

    # ---- vidssave: homepage + JS auth + parse (both param variants) ----
    vs = {}
    try:
        r = requests.get(
            "https://vidssave.com/", headers={"User-Agent": UA}, timeout=15, proxies=px
        )
        vs["home_http"] = r.status_code
        js_urls = re.findall(r'src="(/assets/[^"]+\.js[^"]*)"', r.text) or re.findall(
            r'src="([^"]+\.js[^"]*)"', r.text
        )
        vs["js_files"] = js_urls[:6]
        found = {"auth": set(), "paths": set(), "hosts": set()}
        for u in js_urls[:5]:
            try:
                full = "https://vidssave.com" + u if u.startswith("/") else u
                rj = requests.get(
                    full, headers={"User-Agent": UA}, timeout=15, proxies=px
                )
                found["auth"] |= set(
                    re.findall(r'auth["\']?\s*[:=]\s*["\']([0-9a-f]{8})["\']', rj.text)
                )
                found["auth"] |= set(re.findall(r'(4c9b7d2[0-9a-f])', rj.text))
                found["paths"] |= set(
                    re.findall(r'["\']([^"\']*contentsite[^"\']*)["\']', rj.text)
                )
                found["hosts"] |= set(re.findall(r'api-[a-z]+\.vidssave\.com', rj.text))
            except Exception:  # noqa: BLE001
                continue
        vs["js_auth"] = sorted(found["auth"])[:10]
        vs["js_paths"] = sorted(found["paths"])[:10]
        vs["js_hosts"] = sorted(found["hosts"])[:6]
    except Exception as exc:  # noqa: BLE001
        vs["home_err"] = f"{type(exc).__name__}: {str(exc)[:150]}"

    for variant, extra in (("with_ne", {"no_encrypt": "1"}), ("no_ne", {})):
        try:
            rp = requests.post(
                "https://api.vidssave.com/api/contentsite_api/media/parse",
                data={
                    "hostname": "vidssave.com",
                    "auth": "4c9b7d21",
                    "domain": "api-ak.vidssave.com",
                    "origin": "source",
                    "link": TEST,
                    **extra,
                },
                headers={
                    "User-Agent": UA,
                    "Origin": "https://vidssave.com",
                    "Referer": "https://vidssave.com/",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=20,
                proxies=px,
            )
            try:
                j = rp.json()
                d = j.get("data")
                vs[f"parse_{variant}"] = {
                    "http": rp.status_code,
                    "status": j.get("status"),
                    "msg": j.get("msg"),
                    "data_type": type(d).__name__,
                    "raw": str(j)[:350],
                }
            except Exception:  # noqa: BLE001
                vs[f"parse_{variant}"] = {"http": rp.status_code, "body": rp.text[:250]}
        except Exception as exc:  # noqa: BLE001
            vs[f"parse_{variant}"] = type(exc).__name__
    out["vidssave"] = vs

    # ---- cobalt tracker: status + shape of each candidate URL ----
    trk = {}
    for u in downloader._COBALT_LIST_URLS + [
        "https://instances.cobalt.best/api",
        "https://cobalt.directory/api/instances",
    ]:
        try:
            r = requests.get(
                u,
                headers={
                    "User-Agent": (
                        "clip-studio/1.0 "
                        "(+https://github.com/kashyap-patel123/clip-studio)"
                    )
                },
                timeout=12,
                proxies=px,
            )
            entry = {"http": r.status_code}
            if r.status_code == 200:
                try:
                    data = r.json()
                    entry["json_type"] = type(data).__name__
                    entry["len"] = len(data)
                    entry["sample"] = str(data)[:400]
                except Exception:  # noqa: BLE001
                    entry["body"] = r.text[:200]
            else:
                entry["body"] = r.text[:150]
            trk[u] = entry
        except Exception as exc:  # noqa: BLE001
            trk[u] = type(exc).__name__
    out["cobalt_tracker"] = trk

    # ---- loader.to: download.php + progress poll ----
    ld = {}
    try:
        r = requests.get(
            "https://loader.to/ajax/download.php",
            params={"button": 1, "start": 1, "end": 1, "format": "1080", "url": TEST},
            headers={"Accept": "application/json", "User-Agent": UA},
            timeout=20,
            proxies=px,
        )
        ld["http"] = r.status_code
        try:
            j = r.json()
            ld["resp"] = str(j)[:350]
            pid = j.get("id")
            if pid:
                for _ in range(5):
                    time.sleep(2)
                    for base in (
                        "https://loader.to/ajax/progress.php",
                        "https://p.oceansaver.in/ajax/progress.php",
                    ):
                        try:
                            pr = requests.get(
                                base,
                                params={"id": pid},
                                headers={"Accept": "application/json", "User-Agent": UA},
                                timeout=10,
                                proxies=px,
                            )
                            pj = pr.json()
                            ld["progress"] = str(pj)[:350]
                            if pj.get("download_url") or pj.get("success") in (
                                1,
                                True,
                                "1",
                            ):
                                break
                        except Exception:  # noqa: BLE001
                            continue
                    if ld.get("progress", "").find("download_url") >= 0:
                        break
        except Exception:  # noqa: BLE001
            ld["body"] = r.text[:300]
    except Exception as exc:  # noqa: BLE001
        ld["err"] = type(exc).__name__
    out["loader"] = ld

    # ---- kibelt (keyless cobalt fork): GET path + POST / ----
    kb = {}
    try:
        r = requests.post(
            "https://dl.kibe.lol/",
            json={
                "url": TEST,
                "videoQuality": "1080",
                "downloadMode": "auto",
                "alwaysProxy": True,
            },
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
            timeout=20,
            proxies=px,
        )
        kb["post_http"] = r.status_code
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = r.text
        kb["post"] = str(body)[:350]
    except Exception as exc:  # noqa: BLE001
        kb["post_err"] = type(exc).__name__
    try:
        r = requests.get(
            "https://dl.kibe.lol/" + _quote(TEST, safe=""),
            headers={"Accept": "application/json", "User-Agent": UA},
            timeout=20,
            proxies=px,
        )
        kb["get_http"] = r.status_code
        kb["get"] = r.text[:350]
    except Exception as exc:  # noqa: BLE001
        kb["get_err"] = type(exc).__name__
    out["kibelt"] = kb

    # ---- devyasinx free API: api.txt → /ffx/ ----
    dx = {}
    try:
        rt = requests.get(
            "https://raw.githubusercontent.com/devyasinx/free-video-downloader-api/main/api.txt",
            timeout=12,
            proxies=px,
        )
        base = (rt.text or "").strip().splitlines()[0].strip() if rt.text else ""
        dx["base"] = base
        if base.startswith("http"):
            r = requests.get(
                base.rstrip("/") + "/ffx/" + _quote(TEST, safe=""),
                headers={"Accept": "application/json", "User-Agent": UA},
                timeout=25,
                proxies=px,
            )
            dx["http"] = r.status_code
            dx["resp"] = r.text[:400]
    except Exception as exc:  # noqa: BLE001
        dx["err"] = type(exc).__name__
    out["devyasinx"] = dx

    # ---- gendownload: POST /api/extract ----
    gd = {}
    try:
        r = requests.post(
            "https://gendownload.com/api/extract",
            json={"url": TEST},
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
            timeout=25,
            proxies=px,
        )
        gd["http"] = r.status_code
        gd["resp"] = r.text[:400]
    except Exception as exc:  # noqa: BLE001
        gd["err"] = type(exc).__name__
    out["gendownload"] = gd

    # ---- freeapi.pro: GET /api/alldl ----
    fp = {}
    try:
        r = requests.get(
            "https://freeapi.pro/api/alldl",
            params={"url": TEST},
            headers={"Accept": "application/json", "User-Agent": UA},
            timeout=25,
            proxies=px,
        )
        fp["http"] = r.status_code
        fp["resp"] = r.text[:400]
    except Exception as exc:  # noqa: BLE001
        fp["err"] = type(exc).__name__
    out["freeapi"] = fp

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
