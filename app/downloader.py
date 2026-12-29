"""Download a video from a pasted link (yt-dlp platforms or direct file URL).

Cloud servers get rate-limited (HTTP 429) by YouTube/Facebook more often than
home connections, so this rotates several yt-dlp player clients with backoff,
falls back to public Invidious mirrors for YouTube, and optionally uses the
user's own browser cookies (cookies.txt) — which makes requests look like a
normal browser session.
"""
import glob
import os
import re
import time

import requests

from . import config

_VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".3gp"}
_MAX_DIRECT_BYTES = 600 * 1024 * 1024
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# different player clients hit different rate-limit buckets; rotate through them
_CLIENT_ATTEMPTS = [
    None,                          # yt-dlp defaults
    ["android"],                   # Android app API — usually unthrottled
    ["web_embedded"],              # embedded player — fewest bot checks
    ["ios", "web_embedded"],       # iOS / embedded web player
    ["tv", "web"],                 # TV / desktop web player
    ["mweb"],                      # mobile web player
    ["android_vr"],                # VR app API — rarely rate-limited
]

# free public Invidious instances as an extra YouTube route (they egress from
# their own IPs, which are not throttled the same way as ours)
_INVIDIOUS = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
    "https://invidious.f5.si",
]

_RATE_LIMIT_MSG = (
    "The site is rate-limiting this server (HTTP 429). Fixes that work: "
    "(1) attach your browser cookies.txt below — biggest improvement, "
    "(2) upload the video file instead — always works, "
    "(3) paste a direct .mp4 link, "
    "(4) wait 10–30 minutes and retry."
)


class DownloadError(RuntimeError):
    pass


def validate_url(url):
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise DownloadError("Please paste a valid http(s) link.")
    return url


def _proxies():
    """Optional egress proxy (PROXY_URL) for geo-restricted/throttled fetches."""
    if config.PROXY_URL:
        return {"http": config.PROXY_URL, "https": config.PROXY_URL}
    return None


def download(url, workdir, progress=None, cookies_path=None):
    """Fetch the video into workdir; returns the local file path.

    `progress(pct, stage)` is called with 0..15 (download share of the job).
    """
    url = validate_url(url)

    def cb(pct, stage):
        if progress:
            progress(pct, stage)

    cb(1, "Downloading video from link…")

    # 1) yt-dlp handles YouTube / Facebook / Instagram / TikTok / X / etc.
    last_err = None
    rate_limited = False
    for i, clients in enumerate(_CLIENT_ATTEMPTS):
        try:
            path = _ytdlp(url, workdir, cb, clients, cookies_path)
            if path:
                return path
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            msg = str(exc)
            hit = "429" in msg or "Too Many" in msg or "403" in msg
            rate_limited = rate_limited or hit
            if i < len(_CLIENT_ATTEMPTS) - 1:
                time.sleep(4 if hit else 1.5)  # back off when throttled

    # 2) YouTube via free public Invidious mirrors (different egress IPs)
    if _youtube_id(url):
        try:
            path = _invidious(url, workdir, cb)
            if path:
                return path
        except Exception:  # noqa: BLE001 - instances come and go
            pass

    # 3) direct file URL (e.g. a raw .mp4 link)
    try:
        path = _direct(url, workdir, cb)
        if path:
            return path
    except DownloadError as exc:
        if "429" in str(exc):
            raise DownloadError(_RATE_LIMIT_MSG) from exc
        raise
    except Exception as exc:  # noqa: BLE001
        if "429" in str(exc):
            raise DownloadError(_RATE_LIMIT_MSG) from exc

    if rate_limited:
        raise DownloadError(_friendly(last_err, rate_limited=True))
    if last_err:
        raise DownloadError(_friendly(last_err))
    raise DownloadError(
        "Could not download that link. Use a public video page "
        "(YouTube, Facebook, Instagram, TikTok…) or a direct .mp4 URL — "
        "or upload the video file directly (always works)."
    )


def _friendly(err, rate_limited=False):
    """Turn the raw yt-dlp error into an actionable message (keeps the cause)."""
    msg = str(err).strip().replace("\n", " ")
    if len(msg) > 220:
        msg = msg[:220] + "…"
    if re.search(
        r"confirm you'?re not a bot|sign in to confirm|login required|authentication",
        msg,
        re.I,
    ):
        return (
            "YouTube wants a signed-in session (bot check). "
            "Attach your browser cookies.txt below — this is exactly the fix. "
            f"Underlying error: {msg}"
        )
    if re.search(
        r"not made this video available in your country|geo.restrict|geo-block",
        msg,
        re.I,
    ):
        return (
            "This video is geo-restricted and our server is outside India. "
            "(1) Upload the video file instead — your phone can download it fine, "
            "(2) for links, host the app on an India-region server (Oracle Cloud "
            f"Mumbai has a free tier). Underlying error: {msg}"
        )
    if rate_limited or "429" in msg or "403" in msg:
        return _RATE_LIMIT_MSG + f" Underlying error: {msg}"
    return f"Could not download that link. Underlying error: {msg} — uploading the video file always works."


def _youtube_id(url):
    m = re.search(
        r"(?:youtube\.com/(?:watch\?v=|shorts/|embed/|live/)|youtu\.be/)([\w-]{11})",
        url,
    )
    return m.group(1) if m else None


def _ytdlp(url, workdir, cb, clients=None, cookies_path=None):
    import yt_dlp

    base = os.path.join(workdir, "source")

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if total:
                pct = 1 + int(done / total * 12)
                cb(min(pct, 13), f"Downloading video… {int(done / total * 100)}%")
            else:
                cb(6, "Downloading video…")
        elif d.get("status") == "finished":
            cb(14, "Download complete, preparing…")

    opts = {
        "outtmpl": base + ".%(ext)s",
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/bv*[height<=1080]+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "http_headers": {"User-Agent": _UA},
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "skip_unavailable_fragments": True,
        "sleep_interval": 1,
        "max_sleep_interval": 3,
        # hint an Indian egress for geo-restricted uploads (best-effort:
        # works on some sites; the reliable fix is hosting closer to India)
        "geo_bypass": True,
        "geo_bypass_country": "IN",
    }
    if cookies_path and os.path.exists(cookies_path):
        opts["cookiefile"] = cookies_path
    if config.PROXY_URL:
        opts["proxy"] = config.PROXY_URL
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    return _pick_downloaded(base)


def _invidious_instances():
    """Static list + live discovery of healthy public instances."""
    hosts = list(_INVIDIOUS)
    try:
        r = requests.get(
            "https://api.invidious.io/instances.json?sort_by=health",
            headers={"User-Agent": _UA},
            proxies=_proxies(),
            timeout=15,
        )
        if r.status_code == 200:
            for item in r.json():
                if (
                    isinstance(item, list)
                    and len(item) > 1
                    and isinstance(item[1], dict)
                    and item[1].get("type") == "https"
                ):
                    host = item[0]
                    base = host if host.startswith("http") else "https://" + host
                    if base not in hosts:
                        hosts.append(base)
    except Exception:  # noqa: BLE001 - discovery is best-effort
        pass
    # more instances = better odds one egresses from a country the video allows
    return hosts[:14]


def _invidious(url, workdir, cb):
    """Fetch YouTube streams through free public Invidious instances."""
    vid = _youtube_id(url)
    if not vid:
        return None
    cb(3, "Trying public video mirrors…")

    for inst in _invidious_instances():
        try:
            r = requests.get(
                f"{inst}/api/v1/videos/{vid}",
                headers={"User-Agent": _UA},
                proxies=_proxies(),
                timeout=20,
            )
            if r.status_code != 200:
                continue
            data = r.json()

            # progressive (video+audio) mp4 streams: "formats" or "formatStreams"
            streams = list(data.get("formats") or []) + list(
                data.get("formatStreams") or []
            )
            cands = []
            for fmt in streams:
                src = fmt.get("url")
                if not src:
                    continue
                raw_h = fmt.get("height")
                if raw_h is None and isinstance(fmt.get("resolution"), str):
                    raw_h = fmt["resolution"].replace("p", "").split(" ")[0]
                try:
                    height = int(raw_h)
                except (TypeError, ValueError):
                    height = 0
                if height > 1080:
                    continue
                is_mp4 = fmt.get("container") == "mp4" or "mp4" in str(
                    fmt.get("type") or ""
                )
                cands.append((0 if is_mp4 else 1, -height, src))

            if cands:
                cands.sort()
                with requests.get(
                    cands[0][2],
                    headers={"User-Agent": _UA},
                    proxies=_proxies(),
                    timeout=60,
                    stream=True,
                ) as resp:
                    if resp.status_code == 200:
                        cb(5, "Downloading video via mirror…")
                        path = _save_response(resp, workdir, cb, source_url=cands[0][2])
                        if path:
                            return path

            # last resort on this instance: HLS playlist (has audio too)
            hls = data.get("hlsUrl")
            if hls:
                if hls.startswith("/"):
                    hls = inst + hls
                cb(6, "Downloading video via mirror (HLS)…")
                path = _ffmpeg_fetch(hls, workdir)
                if path:
                    return path
        except Exception:  # noqa: BLE001 - dead instance, try the next one
            continue
    return None


def _ffmpeg_fetch(url, workdir):
    """Grab an HLS stream with ffmpeg (stream copy — no re-encode)."""
    import subprocess

    out = os.path.join(workdir, "source.mp4")
    env = dict(os.environ)
    if config.PROXY_URL:
        env["http_proxy"] = env["https_proxy"] = config.PROXY_URL
    try:
        proc = subprocess.run(
            [
                config.ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
                "-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc", out,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=600,
            env=env,
        )
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 4096:
        return out
    if os.path.exists(out):
        try:
            os.remove(out)
        except OSError:
            pass
    return None


def _direct(url, workdir, cb):
    headers = {"User-Agent": _UA}
    with requests.get(
        url, stream=True, timeout=60, headers=headers, proxies=_proxies()
    ) as resp:
        if resp.status_code == 429:
            raise DownloadError(_RATE_LIMIT_MSG)
        if resp.status_code != 200:
            raise DownloadError(f"Link returned HTTP {resp.status_code}.")
        return _save_response(resp, workdir, cb, source_url=url)


def _save_response(resp, workdir, cb, source_url=""):
    """Stream an open response to disk; returns the path or None."""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    clen = int(resp.headers.get("Content-Length") or 0)
    if "text/html" in ctype:
        raise DownloadError(
            "That link opens a web page, not a video file. "
            "Paste a direct video URL or a supported platform link."
        )
    if clen > _MAX_DIRECT_BYTES:
        raise DownloadError("Video is larger than the 600 MB limit.")

    ext = ".mp4"
    m = re.search(r"\.(mp4|mov|mkv|webm|m4v|avi|3gp)(?:$|[?#])", source_url, re.I)
    if m:
        ext = "." + m.group(1).lower()
    elif "video/" in ctype:
        ext = "." + ctype.split("video/", 1)[1].split(";")[0].split("+")[0]

    out = os.path.join(workdir, "source" + ext)
    done = 0
    with open(out, "wb") as fh:
        for chunk in resp.iter_content(1024 * 256):
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if clen:
                cb(1 + int(done / clen * 13), f"Downloading video… {int(done / clen * 100)}%")
            if done > _MAX_DIRECT_BYTES:
                raise DownloadError("Video is larger than the 600 MB limit.")
    if done < 1024:
        return None
    return out


def _pick_downloaded(base):
    files = sorted(glob.glob(base + ".*"), key=os.path.getmtime, reverse=True)
    for f in files:
        if os.path.splitext(f)[1].lower() in _VIDEO_EXT and os.path.getsize(f) > 1024:
            return f
    return None
