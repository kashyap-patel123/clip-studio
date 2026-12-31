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
    s["auto_mute"] = form.get("auto_mute") == "on"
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
    """Deep probe of every candidate tunnel FROM THIS SERVER (no file downloads)."""
    import time
    from urllib.parse import quote as _quote

    UA = downloader._UA
    px = downloader._proxies()
    out = {}

    def _j(r):
        try:
            return r.json()
        except Exception:  # noqa: BLE001
            return {"_body": r.text[:300]}

    # ---- gendownload: extract for public / bot-check / geo videos + stream
    #      fetchability (Range request) + full format list ----
    gd = {}
    videos = {
        "public": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        "botcheck": "https://www.youtube.com/watch?v=MQz36w_8zJY",
        "geo_in": "https://www.youtube.com/watch?v=wNvSBq81pZQ",
    }
    for name, u in videos.items():
        try:
            r = requests.post(
                "https://gendownload.com/api/extract",
                json={"url": u},
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": UA,
                },
                timeout=30,
                proxies=px,
            )
            j = _j(r)
            entry = {"http": r.status_code}
            if isinstance(j, dict) and j.get("formats"):
                entry["title"] = j.get("title")
                entry["formats"] = [
                    f"{f.get('label')}.{f.get('ext')}"
                    for f in j["formats"][:12]
                ]
                # try streaming the best mp4
                vids = [
                    f
                    for f in j["formats"]
                    if f.get("type") == "video" and f.get("ext") == "mp4"
                ] or [f for f in j["formats"] if f.get("type") == "video"]
                if vids:
                    best = vids[0]
                    sr = requests.get(
                        best["url"],
                        headers={"User-Agent": UA, "Range": "bytes=0-2048"},
                        timeout=25,
                        proxies=px,
                        stream=True,
                    )
                    entry["stream"] = {
                        "http": sr.status_code,
                        "type": sr.headers.get("Content-Type"),
                        "len": sr.headers.get("Content-Length")
                        or sr.headers.get("Content-Range"),
                        "label": best.get("label"),
                    }
                    sr.close()
            else:
                entry["resp"] = str(j)[:300]
            gd[name] = entry
        except Exception as exc:  # noqa: BLE001
            gd[name] = type(exc).__name__
    out["gendownload"] = gd

    # ---- vidssave: fetch ALL js chunks, grep for current API params ----
    vs = {}
    try:
        r = requests.get(
            "https://vidssave.com/", headers={"User-Agent": UA}, timeout=15, proxies=px
        )
        vs["home"] = r.status_code
        js_urls = sorted(
            set(re.findall(r'https://res\.vidssave\.com/[^"\']+\.js', r.text))
            | set(re.findall(r'src="(/[^"]+\.js[^"]*)"', r.text))
        )
        vs["js_count"] = len(js_urls)
        found = {"auth": set(), "paths": set(), "hosts": set(), "status_codes": set()}
        for u in js_urls[:30]:
            try:
                full = "https://vidssave.com" + u if u.startswith("/") else u
                rj = requests.get(
                    full, headers={"User-Agent": UA}, timeout=12, proxies=px
                )
                t = rj.text
                found["auth"] |= set(
                    re.findall(r'auth["\']?\s*[:=]\s*["\']([0-9a-f]{6,})["\']', t)
                )
                found["paths"] |= set(
                    re.findall(r'["\']([^"\']*(?:contentsite|media/parse|media/download)[^"\']*)["\']', t)
                )
                found["hosts"] |= set(re.findall(r'api-[a-z]+\.vidssave\.com', t))
                found["status_codes"] |= set(re.findall(r'status_code["\']?\s*[:=]\s*["\'](\w+)["\']', t))
                found["sse"] = set(re.findall(r'sse/[^"\']+', t))
            except Exception:  # noqa: BLE001
                continue
        vs["js_auth"] = sorted(found["auth"])[:12]
        vs["js_paths"] = sorted(found["paths"])[:12]
        vs["js_hosts"] = sorted(found["hosts"])[:6]
        vs["js_status_codes"] = sorted(found["status_codes"])[:15]
        vs["js_sse"] = sorted(found.get("sse", []))[:6]
    except Exception as exc:  # noqa: BLE001
        vs["err"] = f"{type(exc).__name__}: {str(exc)[:150]}"

    # parse again with any auth discovered above
    auth = (vs.get("js_auth") or ["4c9b7d21"])[0]
    try:
        rp = requests.post(
            "https://api.vidssave.com/api/contentsite_api/media/parse",
            data={
                "hostname": "vidssave.com",
                "auth": auth,
                "domain": "api-ak.vidssave.com",
                "origin": "source",
                "link": videos["public"],
                "no_encrypt": "1",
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
        vs["parse"] = {"http": rp.status_code, "auth_used": auth, **_j(rp)}
        vs["parse"] = {k: str(v)[:200] for k, v in vs["parse"].items()}
    except Exception as exc:  # noqa: BLE001
        vs["parse"] = type(exc).__name__
    out["vidssave"] = vs

    # ---- cobalt tracker (verify=False: their chain fails strict validation) ----
    trk = {}
    for u in downloader._COBALT_LIST_URLS:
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
                verify=False,
            )
            entry = {"http": r.status_code}
            if r.status_code == 200:
                try:
                    data = r.json()
                    items = (
                        data
                        if isinstance(data, list)
                        else (data.get("instances") or [])
                        if isinstance(data, dict)
                        else []
                    )
                    authfree = [
                        str(i.get("api"))
                        for i in items
                        if isinstance(i, dict)
                        and i.get("api")
                        and not (i.get("info") or {}).get("auth")
                        and (i.get("services") or {}).get("youtube") is True
                        and i.get("online") is not False
                    ]
                    entry["total"] = len(items)
                    entry["authfree_yt"] = authfree[:10]
                    entry["sample"] = str(items[:1])[:300]
                except Exception:  # noqa: BLE001
                    entry["body"] = r.text[:200]
            else:
                entry["body"] = r.text[:150]
            trk[u] = entry
        except Exception as exc:  # noqa: BLE001
            trk[u] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["cobalt_tracker"] = trk

    return jsonify(out)


@bp.route("/api/testfetch")
def api_testfetch():
    """Run the full download pipeline for a YouTube URL; report outcome + logs.

    ?maxmb=N — resolve formats but stream at most N MB (proves sustained
    throughput on long videos without waiting for the whole file).
    """
    import shutil
    import tempfile
    import time

    url = (request.args.get("video") or "").strip()
    if not downloader._youtube_id(url):
        return jsonify(error="pass ?video=<youtube url>"), 400
    maxmb = 0
    try:
        maxmb = max(0, int(request.args.get("maxmb") or 0))
    except ValueError:
        pass
    wd = tempfile.mkdtemp(prefix="tf_")
    t0 = time.time()
    logs = []
    orig_log = downloader._log
    downloader._log = lambda m: logs.append(str(m))
    try:
        if maxmb > 0:
            cap = maxmb * 1024 * 1024
            logs.append("routes: gendownload (capped probe)")
            r = requests.post(
                "https://gendownload.com/api/extract",
                json={"url": url},
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": downloader._UA,
                },
                timeout=(8, 30),
                proxies=downloader._proxies(),
            )
            j = r.json()
            if not j.get("formats"):
                return jsonify(
                    ok=False,
                    error=f"extract: {j.get('error') or 'no formats'}",
                    elapsed=round(time.time() - t0, 1),
                    logs=logs,
                )
            vids = [
                f
                for f in j["formats"]
                if f.get("type") == "video" and f.get("url")
            ]

            def _res(f):
                m = re.match(r"(\d+)", str(f.get("label") or "0"))
                return int(m.group(1)) if m else 0

            vids.sort(key=_res, reverse=True)
            got = 0
            ctype = ""
            stopped = False
            last_err = ""
            for f in vids[:2]:
                try:
                    with requests.get(
                        f["url"],
                        headers={
                            "User-Agent": downloader._UA,
                            "Referer": "https://gendownload.com/",
                        },
                        proxies=downloader._proxies(),
                        timeout=(10, 120),
                        stream=True,
                    ) as resp:
                        if resp.status_code not in (200, 206):
                            last_err = f"stream HTTP {resp.status_code}"
                            continue
                        ctype = resp.headers.get("Content-Type", "")
                        got = 0
                        for chunk in resp.iter_content(256 * 1024):
                            got += len(chunk)
                            if got >= cap:
                                stopped = True
                                break
                        if got:
                            break
                except Exception as exc:  # noqa: BLE001
                    last_err = f"stream {type(exc).__name__}"
                    continue
            return jsonify(
                ok=got > 0,
                title=j.get("title"),
                label=vids[0].get("label") if vids else None,
                bytes=got,
                capped=stopped,
                ctype=ctype,
                error=last_err or None,
                elapsed=round(time.time() - t0, 1),
                logs=logs,
            )
        path = downloader.download(url, wd)
        size = os.path.getsize(path) if path and os.path.exists(path) else 0
        return jsonify(
            ok=True,
            file=os.path.basename(path),
            size=size,
            elapsed=round(time.time() - t0, 1),
            logs=logs,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify(
            ok=False,
            error=str(exc)[:600],
            elapsed=round(time.time() - t0, 1),
            logs=logs,
        )
    finally:
        downloader._log = orig_log
        shutil.rmtree(wd, ignore_errors=True)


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
