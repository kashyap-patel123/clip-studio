"""Download a video from a pasted link (yt-dlp platforms or direct file URL).

Cloud servers get rate-limited (HTTP 429) by YouTube/Facebook more often than
home connections, so this retries across several yt-dlp player clients with
backoff, and optionally uses the user's own browser cookies (cookies.txt) —
which makes the request look like a normal browser session.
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
    ["ios", "web_embedded"],       # iOS / embedded web player
    ["tv", "web"],                 # TV / desktop web player
]

_RATE_LIMIT_MSG = (
    "The site is rate-limiting this server (HTTP 429). Fixes that work: "
    "(1) upload the video file instead — always works, "
    "(2) paste a direct .mp4 link, "
    "(3) attach your browser cookies.txt below, "
    "(4) wait 10–30 minutes and retry."
)


class DownloadError(RuntimeError):
    pass


def validate_url(url):
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise DownloadError("Please paste a valid http(s) link.")
    return url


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
    for i, clients in enumerate(_CLIENT_ATTEMPTS):
        try:
            path = _ytdlp(url, workdir, cb, clients, cookies_path)
            if path:
                return path
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            msg = str(exc)
            rate_limited = "429" in msg or "Too Many" in msg or "403" in msg
            if i < len(_CLIENT_ATTEMPTS) - 1:
                # back off longer when the site is throttling us
                time.sleep(4 if rate_limited else 1.5)
            elif rate_limited:
                raise DownloadError(_RATE_LIMIT_MSG) from exc

    # 2) direct file URL (e.g. a raw .mp4 link)
    try:
        path = _direct(url, workdir, cb)
        if path:
            return path
    except DownloadError:
        raise
    except Exception as exc:  # noqa: BLE001
        if "429" in str(exc):
            raise DownloadError(_RATE_LIMIT_MSG) from exc

    if last_err:
        raise DownloadError(
            f"Could not download that link ({last_err}). "
            "Upload the video file instead, or paste a direct .mp4 URL."
        )
    raise DownloadError(
        "Could not download that link. Use a public video page "
        "(YouTube, Facebook, Instagram, TikTok…) or a direct .mp4 URL — "
        "or upload the video file directly (always works)."
    )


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
        # gentle pacing so we look less like a bot
        "sleep_interval": 1,
        "max_sleep_interval": 3,
    }
    if cookies_path and os.path.exists(cookies_path):
        opts["cookiefile"] = cookies_path
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    files = sorted(glob.glob(base + ".*"), key=os.path.getmtime, reverse=True)
    for f in files:
        if os.path.splitext(f)[1].lower() in _VIDEO_EXT and os.path.getsize(f) > 1024:
            return f
    return None


def _direct(url, workdir, cb):
    headers = {"User-Agent": _UA}
    with requests.get(url, stream=True, timeout=60, headers=headers) as resp:
        if resp.status_code == 429:
            raise DownloadError(_RATE_LIMIT_MSG)
        if resp.status_code != 200:
            raise DownloadError(f"Link returned HTTP {resp.status_code}.")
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
        m = re.search(r"\.(mp4|mov|mkv|webm|m4v|avi|3gp)(?:$|[?#])", url, re.I)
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
    if os.path.getsize(out) < 1024:
        raise DownloadError("Downloaded file is empty or invalid.")
    return out
