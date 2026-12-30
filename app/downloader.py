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
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import urllib3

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

# community cobalt instances (cobalt.directory) — keyless fallback list used
# when the live instance tracker is unreachable; the tracker (which knows
# which instances dropped auth requirements) is preferred at runtime
_COBALT_APIS = [
    "https://download.cloudwaddie.com",
    "https://cobalt-api.meowing.de",
    "https://cobalt-api.wbreiler.com",
    "https://capi.3kh0.net",
    "https://cobalt-alpha.canine.tools",
    "https://api.cobalt.hackclub.com",
    "https://cobaltapi.kittycat.boo",
    "https://cobaltapi.squair.xyz",
    "https://cobalt-api.lamps-dev.dev",
    "https://api.cobalt.rpkiinval.id",
]
_COBALT_LIST_URLS = [
    "https://instances.cobalt.best/api/instances.json",
    "https://instances.cobalt.best/instances.json",
]
_COBALT_CACHE = {"t": 0.0, "apis": []}


def _cobalt_instances():
    """Live cobalt instance list: online, no auth, working YouTube, best first.

    Cached for 10 minutes; falls back to the static list when the tracker
    is unreachable. Many instances now require a JWT, so the live list
    (info.auth == false) matters.
    """
    now = time.time()
    if _COBALT_CACHE["apis"] and now - _COBALT_CACHE["t"] < 600:
        return list(_COBALT_CACHE["apis"])
    apis = []
    for u in _COBALT_LIST_URLS:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
                r = requests.get(
                    u,
                    headers={
                        "User-Agent": (
                            "clip-studio/1.0 "
                            "(+https://github.com/kashyap-patel123/clip-studio)"
                        )
                    },
                    timeout=12,
                    proxies=_proxies(),
                    verify=False,  # their cert chain fails strict validation here
                )
                # up to two JS-challenge hops (signed window.location.replace)
                for _hop in range(2):
                    text = r.text or ""
                    if "window.location.replace" not in text:
                        break
                    m = re.search(r"window\.location\.replace\('([^']+)'\)", text)
                    if not m:
                        break
                    nxt = m.group(1)
                    if nxt.startswith("/"):
                        nxt = "https://instances.cobalt.best" + nxt
                    r = requests.get(
                        nxt,
                        headers={
                            "User-Agent": (
                                "clip-studio/1.0 "
                                "(+https://github.com/kashyap-patel123/clip-studio)"
                            )
                        },
                        timeout=12,
                        proxies=_proxies(),
                        verify=False,
                    )
            data = r.json()
            if isinstance(data, dict) and isinstance(data.get("instances"), list):
                items = data["instances"]
            elif isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                items = list(data.values())
            else:
                items = []
            cands = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                api = str(it.get("api") or "").strip()
                if not api:
                    continue
                if it.get("online") is False:
                    continue
                if (it.get("info") or {}).get("auth"):
                    continue  # requires an API key/JWT
                yt = (it.get("services") or {}).get("youtube")
                if yt is not True:
                    continue  # only instances verified working for YouTube
                try:
                    score = float(it.get("score") or 0)
                except (TypeError, ValueError):
                    score = 0.0
                cands.append((score, api))
            cands.sort(reverse=True)
            apis = [
                ("https://" + a.split("://", 1)[-1]) for _, a in cands[:8]
            ]
            _log(f"cobalt tracker {u}: {len(items)} items -> {len(apis)} usable")
            if apis:
                break
        except Exception as exc:  # noqa: BLE001 - tracker is best-effort
            _log(f"cobalt tracker {u}: {type(exc).__name__}")
            continue
    if not apis:
        apis = list(_COBALT_APIS)
    _COBALT_CACHE.update(t=now, apis=apis)
    return list(apis)

_RATE_LIMIT_MSG = (
    "The site is rate-limiting this server (HTTP 429). Fixes that work: "
    "(1) attach your browser cookies.txt below — biggest improvement, "
    "(2) upload the video file instead — always works, "
    "(3) paste a direct .mp4 link, "
    "(4) wait 10–30 minutes and retry. "
    "For a detailed server-side report open /api/diag."
)

_FETCH_BUDGET_S = 120  # hard cap for the whole link-fetch stage


class DownloadError(RuntimeError):
    pass


def _log(msg):
    """Surface fetch-pipeline diagnostics in the server log (Render shows these)."""
    print(f"[fetch] {msg}", file=sys.stderr, flush=True)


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


def download(url, workdir, progress=None, cookies_path=None, meta=None):
    """Fetch the video into workdir; returns the local file path.

    Bounded by a hard time budget so a failing link can never hang the UI:
    mirrors → yt-dlp → direct file → free-proxy fallback, in an order that
    favours the fastest route for the given situation.
    When *meta* is a dict, it receives {"title": <source title>} on success.
    """
    url = validate_url(url)
    deadline = time.time() + _FETCH_BUDGET_S
    state = {"err": None, "rate": False, "geo": False}

    def cb(pct, stage):
        if progress:
            progress(pct, stage)

    cb(1, "Downloading video from link…")

    is_yt = bool(_youtube_id(url))
    use_cookies = bool(cookies_path and os.path.exists(cookies_path))

    inv_stage = (lambda: _stage_inv(url, workdir, cb, deadline, state)) if is_yt else None
    yt_stage = lambda: _stage_ytdlp(url, workdir, cb, cookies_path, deadline, state)
    direct_stage = (lambda: _stage_direct(url, workdir, cb, state)) if not is_yt else None
    proxy_stage = lambda: _stage_proxy(url, workdir, cb, deadline, state, cookies_path)
    savenow_stage = (
        (lambda: _savenow(url, workdir, cb, deadline, state))
        if config.SAVENOW_API_KEY
        else None
    )
    vidssave_stage = lambda: _vidssave(url, workdir, cb, deadline, state)
    cobalt_stage = lambda: _cobalt(url, workdir, cb, deadline, state)
    gendownload_stage = lambda: _gendownload(url, workdir, cb, deadline, state)

    # order matters: our IP is rate-limited, so without cookies we try the
    # tunnels (their egress) first; with cookies yt-dlp usually succeeds fast.
    # gendownload first — proven working from this server (1080p, bot-check
    # videos included); free tunnels before the paid savenow route.
    order = [
        ("gendownload", gendownload_stage),
        ("vidssave", vidssave_stage),
        ("cobalt", cobalt_stage),
    ]
    if savenow_stage:
        order.append(("savenow", savenow_stage))
    if is_yt and not use_cookies:
        order += [("mirrors", inv_stage), ("yt-dlp", yt_stage)]
    elif is_yt:
        order += [("yt-dlp", yt_stage), ("mirrors", inv_stage)]
    else:
        order.append(("yt-dlp", yt_stage))
    if direct_stage:
        order.append(("direct", direct_stage))
    order.append(("proxy", proxy_stage))
    _log("routes: " + ", ".join(n for n, _ in order))

    for name, stage in order:
        if stage is None:
            continue
        if time.time() > deadline - 5:
            _log(f"{name}: skipped — time budget exhausted")
            break
        hint_before = state.get("hint")
        path = stage()
        if path:
            _log(f"{name}: OK")
            if meta is not None and state.get("title"):
                meta["title"] = state["title"]
            return path
        hint_now = state.get("hint")
        if hint_now and hint_now != hint_before:
            _log(f"{name}: no result | {hint_now}")
        else:
            _log(f"{name}: no result")

    hint = f" [{state['hint']}]" if state.get("hint") else ""
    if state["rate"] or (state["err"] and "429" in str(state["err"])):
        raise DownloadError(
            _friendly(state["err"] or Exception("HTTP 429"), rate_limited=True)
            + hint
        )
    if state["err"]:
        raise DownloadError(_friendly(state["err"]) + hint)
    raise DownloadError(
        "Could not download that link. Use a public video page "
        "(YouTube, Facebook, Instagram, TikTok…) or a direct .mp4 URL — "
        "or upload the video file directly (always works)."
    )


def _stage_inv(url, workdir, cb, deadline, state):
    try:
        # mirrors get their own sub-budget so they can't eat the whole fetch
        mirror_deadline = min(deadline, time.time() + 30)
        path = _invidious(url, workdir, cb, deadline=mirror_deadline, state=state)
        if path:
            return path
        state["hint"] = "mirrors: no instance returned a stream"
    except Exception as exc:  # noqa: BLE001 - instances come and go
        if state["err"] is None:
            state["err"] = exc
        state["hint"] = f"mirrors: {exc}"
    return None


def _stage_ytdlp(url, workdir, cb, cookies_path, deadline, state):
    """yt-dlp with client rotation — each client hits a different rate-limit
    bucket, so a 429 on one says nothing about the next; only the clock stops us."""
    # reserve the tail of the budget for the proxy fallback when it may run
    reserve = 30 if (not cookies_path and not config.PROXY_URL) else 8
    for i, clients in enumerate(_CLIENT_ATTEMPTS):
        if time.time() > deadline - reserve:
            break
        try:
            path = _ytdlp(url, workdir, cb, clients, cookies_path, state=state)
            if path:
                return path
        except Exception as exc:  # noqa: BLE001
            state["err"] = exc
            msg = str(exc)
            hit = "429" in msg or "Too Many" in msg or "403" in msg
            state["rate"] = state["rate"] or hit
            geo = bool(
                re.search(r"not made this video available|geo.restrict", msg, re.I)
            )
            if geo:
                state["geo"] = True
                # Switching player clients never bypasses an IP geo-block.
                _log("yt-dlp: geo-restricted on server IP — stopping client rotation")
                break
            if i < len(_CLIENT_ATTEMPTS) - 1:
                time.sleep(5 if hit else 1.5)
    return None


def _stage_direct(url, workdir, cb, state):
    try:
        return _direct(url, workdir, cb)
    except DownloadError as exc:
        if "429" in str(exc):
            state["rate"] = True
        if state["err"] is None and "web page" not in str(exc):
            state["err"] = exc
    except Exception as exc:  # noqa: BLE001
        if "429" in str(exc):
            state["rate"] = True
        if state["err"] is None:
            state["err"] = exc
    return None


def _stage_proxy(url, workdir, cb, deadline, state, cookies_path):
    """Last resort: yt-dlp through a working free public proxy.

    Proxies are only used WITHOUT cookies — routing your session cookies
    through random free proxies would expose your account.
    """
    if cookies_path:
        _log("proxy: skipped (cookies attached)")
        return None
    if config.PROXY_URL:
        _log("proxy: skipped (PROXY_URL already configured)")
        return None
    if time.time() > deadline - 25:
        _log("proxy: skipped (not enough time left in budget)")
        return None
    cb(10, "Trying alternate connections…")
    india_only = bool(state.get("geo"))
    candidates = _free_proxies(india_only=india_only)
    if not candidates:
        _log(f"proxy: no free {'India ' if india_only else ''}proxies fetched")
        return None
    working = _find_working_proxies(candidates[:30], max_working=3, timeout=4)
    _log(
        f"proxy: probed {min(len(candidates), 30)} "
        f"{'India ' if india_only else ''}proxies -> {len(working)} reached YouTube"
    )
    for proxy in working:
        if time.time() > deadline - 12:
            break
        try:
            path = _ytdlp(url, workdir, cb, None, None, proxy=proxy, state=state)
            if path:
                return path
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if state["err"] is None or "429" in msg:
                state["err"] = exc
            state["rate"] = state["rate"] or ("429" in msg or "403" in msg)
            _log(f"proxy {proxy}: {msg[:120]}")
    return None


def _find_working_proxies(proxies, max_working=3, timeout=4):
    """Probe candidates in parallel and return up to max_working that reach YouTube."""
    if not proxies:
        return []
    working = []
    with ThreadPoolExecutor(max_workers=min(12, len(proxies))) as pool:
        futs = {pool.submit(_proxy_reaches_youtube, p, timeout): p for p in proxies}
        for fut in as_completed(futs):
            try:
                if fut.result():
                    working.append(futs[fut])
                    if len(working) >= max_working:
                        break
            except Exception:  # noqa: BLE001
                continue
    return working


def _free_proxies(india_only=False):
    """Free public proxies — Indian ones first (they dodge geo blocks too)."""
    sources = [
        # Indian proxies first — they dodge geo-restricted uploads too
        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/"
        "proxies/countries/IN/data.txt",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http"
        "&country=in&ssl=all&anonymity=all",
        "https://proxylist.geonode.com/api/proxy-list?limit=40&page=1"
        "&sort_by=lastChecked&sort_type=desc&country=IN&protocols=http%2Chttps",
    ]
    if not india_only:
        sources += [
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
            "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http"
            "&country=all&ssl=all&anonymity=elite",
        ]
    found = []
    for src in sources:
        try:
            r = requests.get(
                src,
                headers={"User-Agent": _UA},
                proxies=_proxies(),
                timeout=8,
            )
            if r.status_code != 200:
                continue
            if "geonode" in src:
                for item in r.json().get("data") or []:
                    ip, port = item.get("ip"), item.get("port")
                    if ip and port:
                        found.append(f"http://{ip}:{port}")
            else:
                found.extend(
                    f"http://{line.strip()}"
                    for line in r.text.splitlines()
                    if line.strip()
                )
        except Exception:  # noqa: BLE001
            continue
        if len(found) >= 40:
            break
    return list(dict.fromkeys(found))


def _proxy_reaches_youtube(proxy, timeout=4):
    """Short probe: can this proxy reach YouTube at all?"""
    try:
        r = requests.get(
            "https://www.youtube.com/generate_204",
            headers={"User-Agent": _UA},
            proxies={"http": proxy, "https": proxy},
            timeout=timeout,
        )
        return r.status_code == 204
    except Exception:  # noqa: BLE001
        return False


def _savenow(url, workdir, cb, deadline, state):
    """Premium tunnel route via video-download-api.com (p.savenow.to).

    Their servers fetch the video (their egress, their IP reputation) — the
    same mechanism every 'works without cookies' downloader site uses.
    Requires SAVENOW_API_KEY; skipped entirely when unset.
    """
    key = config.SAVENOW_API_KEY
    if not key or time.time() > deadline - 30:
        return None
    cb(2, "Preparing download…")
    try:
        r = requests.get(
            "https://p.savenow.to/api/v2/download",
            params={"format": "1080", "url": url, "apikey": key},
            headers={"User-Agent": _UA, "Accept": "application/json"},
            proxies=_proxies(),
            timeout=20,
        )
        data = {}
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            pass
        if r.status_code != 200 or not data.get("progress_url"):
            msg = str(
                data.get("message")
                or data.get("error")
                or f"HTTP {r.status_code}"
            )
            hint = f"Premium route: {msg}"
            if data.get("top_up_url"):
                hint += f" ({data['top_up_url']})"
            state["hint"] = hint
            return None
        progress_url = data["progress_url"]
    except Exception as exc:  # noqa: BLE001
        if state["err"] is None:
            state["err"] = exc
        return None

    poll_until = min(deadline, time.time() + 75)
    while time.time() < poll_until:
        try:
            pr = requests.get(
                progress_url,
                headers={"User-Agent": _UA, "Accept": "application/json"},
                proxies=_proxies(),
                timeout=15,
            )
            pj = pr.json()
        except Exception:  # noqa: BLE001
            time.sleep(1.5)
            continue
        if pj.get("title") and not state.get("title"):
            state["title"] = str(pj["title"])
        prog = int(pj.get("progress") or 0)
        cb(min(2 + int(prog / 1000 * 12), 14), f"Downloading… {prog // 10}%")
        if prog >= 1000:
            ok = pj.get("success") in (1, True, "1", "true")
            durl = str(pj.get("download_url") or "")
            if ok and durl:
                cb(14, "Fetching prepared file…")
                try:
                    with requests.get(
                        durl,
                        headers={"User-Agent": _UA},
                        proxies=_proxies(),
                        timeout=60,
                        stream=True,
                    ) as resp:
                        return _save_response(
                            resp, workdir, cb, source_url=durl
                        )
                except Exception as exc:  # noqa: BLE001
                    if state["err"] is None:
                        state["err"] = exc
                    return None
            msg = str(pj.get("message") or pj.get("text") or "job failed")
            hint = f"Premium route: {msg}"
            if pj.get("error_code"):
                hint += f" [{pj['error_code']}]"
            if pj.get("top_up_url"):
                hint += f" ({pj['top_up_url']})"
            state["hint"] = hint
            return None
        time.sleep(1.5)
    return None  # still running — never resubmit (a new request charges again)


# --- Vidssave tunnel (api.vidssave.com): free, keyless, same mechanism the
# vidssave.com site itself uses; their servers fetch from YouTube for us. ---
_VS_BASE = "https://api.vidssave.com/api/contentsite_api"
_VS_SSE = "https://api.vidssave.com/sse/contentsite_api"
_VS_AUTH = "4c9b7d21"
_VS_SSE_AUTH = "20250901majwlqo"
_VS_DOMAIN = "api-ak.vidssave.com"
_VS_KEY = ("4c9b7d2e" * 3 + "4c9b7d21").encode()  # AES-256 key, 32 bytes
_VS_HEADERS = {
    "User-Agent": _UA,
    "Origin": "https://vidssave.com",
    "Referer": "https://vidssave.com/",
    "Content-Type": "application/x-www-form-urlencoded",
}


def _vs_decrypt(payload):
    """AES-256-CBC + zero padding (their responses are encrypted JSON)."""
    import base64
    import json as _json

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = base64.b64decode(payload)
    dec = Cipher(algorithms.AES(_VS_KEY), modes.CBC(_VS_KEY[:16])).decryptor()
    pt = dec.update(raw) + dec.finalize()
    return _json.loads(pt.rstrip(b"\x00").decode("utf-8"))


def _vs_data(j):
    """API envelope: decrypt data when it arrives as an encrypted string."""
    data = j.get("data")
    if isinstance(data, str):
        return _vs_decrypt(data)
    return data


def _vs_quality(x):
    try:
        return int(str(x.get("quality") or "0").lower().replace("p", ""))
    except ValueError:
        return 0


def _vidssave(url, workdir, cb, deadline, state):
    """Free keyless tunnel via Vidssave's public web API.

    One quick retry: their fetch task sometimes fails transiently (their
    egress hitting YouTube throttling), which shows up as an instant
    "failed" SSE event.
    """
    if time.time() > deadline - 45:
        return None
    t0 = time.time()
    for attempt in (1, 2):
        path = _vidssave_attempt(url, workdir, cb, deadline, state)
        if path:
            return path
        if (
            attempt == 1
            and time.time() - t0 < 15
            and time.time() <= deadline - 45
            and "parse: failed" not in (state.get("hint") or "").lower()
        ):
            _log(f"vidssave attempt 1 failed fast ({state.get('hint')}) — retrying")
            continue
        break
    return None


def _vidssave_attempt(url, workdir, cb, deadline, state):
    cb(2, "Resolving video link…")
    try:
        r = requests.post(
            f"{_VS_BASE}/media/parse",
            data={
                "hostname": "vidssave.com",
                "auth": _VS_AUTH,
                "domain": _VS_DOMAIN,
                "origin": "source",
                "link": url,
                "no_encrypt": "1",
            },
            headers=_VS_HEADERS,
            proxies=_proxies(),
            timeout=30,
        )
        if r.status_code != 200:
            state["hint"] = f"VidsSave route: HTTP {r.status_code}"
            return None
        j = r.json()
        if j.get("status") != 1:
            state["hint"] = f"VidsSave route: parse: {j.get('msg') or 'bad status'}"
            return None
        data = _vs_data(j)
        if isinstance(data, dict) and data.get("title"):
            state["title"] = str(data["title"])
        resources = list((data or {}).get("resources") or [])
    except Exception as exc:  # noqa: BLE001
        if state["err"] is None:
            state["err"] = exc
        state["hint"] = f"VidsSave route: {exc}"
        return None

    videos = [x for x in resources if str(x.get("type") or "").lower() == "video"]
    pool = videos or resources
    if not pool:
        state["hint"] = "VidsSave route: no downloadable formats"
        return None
    eligible = [x for x in pool if 0 < _vs_quality(x) <= 1080] or pool
    pick = max(eligible, key=_vs_quality)
    content = pick.get("resource_content")
    if not content:
        state["hint"] = "VidsSave route: missing format token"
        return None

    if time.time() > deadline - 25:
        return None
    cb(5, "Preparing download…")
    try:
        r2 = requests.post(
            f"{_VS_BASE}/media/download",
            data={
                "hostname": "vidssave.com",
                "auth": _VS_AUTH,
                "domain": _VS_DOMAIN,
                "request": content,
                "no_encrypt": "1",
            },
            headers=_VS_HEADERS,
            proxies=_proxies(),
            timeout=25,
        )
        j2 = r2.json()
        task = _vs_data(j2)
        task_id = (task or {}).get("task_id")
        if j2.get("status") != 1 or not task_id:
            state["hint"] = f"VidsSave route: task: {j2.get('msg') or 'no task id'}"
            return None
    except Exception as exc:  # noqa: BLE001
        state["hint"] = f"VidsSave route: {exc}"
        return None

    # poll their SSE stream for the ready link
    from urllib.parse import quote as _quote

    sse_url = (
        f"{_VS_SSE}/media/download_query?auth={_VS_SSE_AUTH}"
        f"&domain={_VS_DOMAIN}&task_id={_quote(str(task_id))}"
        f"&download_domain=vidssave.com&origin=content_site"
    )
    cb(7, "Waiting for the file…")
    link = None
    poll_until = min(deadline - 12, time.time() + 55)
    try:
        with requests.get(
            sse_url,
            headers={
                "User-Agent": _UA,
                "Referer": "https://vidssave.com/",
                "Accept": "text/event-stream",
            },
            proxies=_proxies(),
            timeout=(10, 15),
            stream=True,
        ) as sse:
            if sse.status_code != 200:
                state["hint"] = f"VidsSave route: sse HTTP {sse.status_code}"
                _log(state["hint"])
                return None
            for raw in sse.iter_lines(decode_unicode=True):
                if time.time() > poll_until:
                    break
                if not raw or not raw.startswith("data:"):
                    continue
                try:
                    import json as _json

                    ev = _json.loads(raw[5:].strip())
                except Exception:  # noqa: BLE001
                    continue
                if ev.get("download_link"):
                    link = ev["download_link"]
                    break
                if ev.get("status") in ("failed", "error") or ev.get("error"):
                    msg = str(
                        ev.get("message")
                        or ev.get("error")
                        or ev.get("msg")
                        or ev.get("status")
                        or "failed"
                    )
                    if isinstance(ev.get("error"), dict):
                        msg = str(ev["error"].get("code") or msg)
                    state["hint"] = f"VidsSave route: sse: {msg}"
                    _log(f"vidssave sse event: {raw[5:].strip()[:300]}")
                    return None
    except Exception as exc:  # noqa: BLE001
        state["hint"] = f"VidsSave route: {exc}"
        return None
    if not link:
        state["hint"] = "VidsSave route: timed out waiting for file"
        return None

    # follow the one-shot redirect to the real file URL
    try:
        head = requests.get(
            link,
            headers={"User-Agent": _UA, "Referer": "https://vidssave.com/"},
            proxies=_proxies(),
            timeout=25,
            allow_redirects=False,
        )
        direct = head.headers.get("Location") or link
    except Exception:  # noqa: BLE001
        direct = link

    cb(12, "Downloading video…")
    try:
        with requests.get(
            direct,
            headers={"User-Agent": _UA, "Referer": "https://vidssave.com/"},
            proxies=_proxies(),
            timeout=60,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                state["hint"] = f"VidsSave route: file HTTP {resp.status_code}"
                return None
            return _save_response(resp, workdir, cb, source_url=direct)
    except Exception as exc:  # noqa: BLE001
        state["hint"] = f"VidsSave route: {exc}"
        return None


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
            "No cookies? Set SAVENOW_API_KEY (free test key at "
            "video-download-api.com) on the server as a fallback. "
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


def _gendownload(url, workdir, cb, deadline, state):
    """Keyless tunnel via gendownload.com: extract formats, stream via them.

    Their server fetches metadata and hosts the bytes (dl.gendownload.com
    stream tokens) — proven working from this egress for bot-check-blocked
    YouTube videos, up to 1080p mp4.
    """
    if time.time() > deadline - 30:
        return None
    cb(3, "Resolving video link…")
    j = None
    last_err = None
    gd_end = min(deadline - 25, time.time() + 55)  # wall cap: don't starve later routes
    for attempt, to in ((1, 30), (2, 30)):
        if time.time() > gd_end:
            break
        t1 = time.time()
        try:
            r = requests.post(
                "https://gendownload.com/api/extract",
                json={"url": url},
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": _UA,
                },
                timeout=(8, to),
                proxies=_proxies(),
            )
            j = r.json()
        except Exception as exc:  # noqa: BLE001
            last_err = f"extract {type(exc).__name__}"
            j = None
            # a real hang (their backend stuck, e.g. geo checks) won't get
            # faster on retry — only retry fast connection blips
            if isinstance(exc, (requests.Timeout, requests.ConnectionError)) and (
                time.time() - t1 >= 10
            ):
                break
            continue
        if isinstance(j, dict) and j.get("formats"):
            break
        last_err = str(
            (j or {}).get("error")
            or (j or {}).get("message")
            or "no formats"
        )[:120]
        j = None
        if r.status_code == 200:
            break  # definitive API answer — retrying won't change it
    if not isinstance(j, dict) or not j.get("formats"):
        state["hint"] = f"Gendownload: {last_err or 'extract failed'}"
        return None
    if j.get("title") and not state.get("title"):
        state["title"] = str(j["title"])

    def _res(f):
        m = re.match(r"(\d+)", str(f.get("label") or "0"))
        return int(m.group(1)) if m else 0

    vids = [f for f in j["formats"] if f.get("type") == "video" and f.get("url")]
    vids.sort(key=_res, reverse=True)
    if not vids:
        state["hint"] = "Gendownload: no video formats offered"
        return None

    # stream TTFB varies a lot (their backend prefetches the file first) —
    # give it up to 2 minutes; the entry guard bounds how late we may start
    for f in vids[:2]:
        if time.time() > deadline - 18:
            break
        cb(8, "Downloading video…")
        try:
            with requests.get(
                f["url"],
                headers={"User-Agent": _UA, "Referer": "https://gendownload.com/"},
                proxies=_proxies(),
                timeout=(10, 120),
                stream=True,
            ) as resp:
                if resp.status_code not in (200, 206):
                    state["hint"] = (
                        f"Gendownload: stream HTTP {resp.status_code}"
                    )
                    _log(
                        f"gendownload stream[{f.get('label')}] "
                        f"HTTP {resp.status_code}"
                    )
                    continue
                path = _save_response(resp, workdir, cb, source_url=f["url"])
                if path:
                    return path
        except DownloadError as exc:
            state["hint"] = f"Gendownload: {exc}"
            _log(f"gendownload stream[{f.get('label')}]: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            state["hint"] = f"Gendownload: {type(exc).__name__}"
            _log(f"gendownload stream[{f.get('label')}]: {type(exc).__name__}")
            continue
    return None


def _cobalt(url, workdir, cb, deadline, state):
    """Tunnel via community cobalt instances (cobalt.directory).

    Keyless public APIs; each instance fetches the video from its own IP, so
    YouTube's bot-check never sees our server. Tries a handful of instances
    until one returns a tunnel/redirect URL we can stream.
    """
    if time.time() > deadline - 25:
        return None
    body = {
        "url": url,
        "videoQuality": "1080",
        "youtubeVideoCodec": "h264",
        "downloadMode": "auto",
        "filenameStyle": "basic",
        "disableMetadata": True,
        "alwaysProxy": True,  # force a tunnel so bytes flow through their server
    }
    last = None
    for api in _cobalt_instances():
        if time.time() > deadline - 22:
            break
        host = api.split("//", 1)[-1]
        try:
            r = requests.post(
                api + "/",
                json=body,
                headers={
                    "User-Agent": _UA,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Origin": api,
                    "Referer": api + "/",
                },
                proxies=_proxies(),
                timeout=(10, 20),
            )
            j = r.json()
        except Exception as exc:  # noqa: BLE001 - instances come and go
            last = f"{host}: {exc.__class__.__name__}"
            _log(f"cobalt {host}: {exc.__class__.__name__}")
            continue
        st = j.get("status")
        target = None
        if st in ("tunnel", "redirect") and j.get("url"):
            target = j["url"]
        elif st == "picker":
            items = j.get("picker") or []
            target = next(
                (it.get("url") for it in items if isinstance(it, dict) and it.get("url")),
                None,
            )
        if not target:
            err = j.get("error")
            code = (
                err.get("code")
                if isinstance(err, dict)
                else (str(err) if err else None)
            ) or f"http {r.status_code}"
            last = f"{host}: {code}"
            _log(f"cobalt {host}: {st or 'error'} ({code})")
            continue
        cb(8, "Downloading video…")
        try:
            with requests.get(
                target,
                headers={"User-Agent": _UA, "Referer": api + "/"},
                proxies=_proxies(),
                timeout=(10, 60),
                stream=True,
            ) as resp:
                if resp.status_code != 200:
                    last = f"{host}: file HTTP {resp.status_code}"
                    _log(f"cobalt {host}: tunnel HTTP {resp.status_code}")
                    continue
                path = _save_response(resp, workdir, cb, source_url=target)
                if path:
                    return path
                last = f"{host}: empty file"
        except Exception as exc:  # noqa: BLE001
            last = f"{host}: {exc.__class__.__name__}"
            _log(f"cobalt {host}: fetch {exc.__class__.__name__}")
            continue
    if last:
        state["hint"] = f"Cobalt route: {last}"
    return None


def _ytdlp(url, workdir, cb, clients=None, cookies_path=None, proxy=None, state=None):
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
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "skip_unavailable_fragments": True,
        "sleep_interval": 1,
        "max_sleep_interval": 3,
        # note: no geo_bypass/http_headers overrides — yt-dlp's own per-client
        # headers and defaults are correct; faking X-Forwarded-For only risks
        # tripping anti-abuse checks (geo limits are enforced on our real IP).
    }
    if cookies_path and os.path.exists(cookies_path):
        opts["cookiefile"] = cookies_path
    if proxy:
        opts["proxy"] = proxy
    elif config.PROXY_URL:
        opts["proxy"] = config.PROXY_URL
    # use formats that don't require a browser PO-token (datacenter IPs rarely
    # get one) — otherwise extraction fails even when streams exist
    extractor_args = {"formats": "missing_pot"}
    if clients:
        extractor_args["player_client"] = clients
    opts["extractor_args"] = {"youtube": extractor_args}

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if state is not None and isinstance(info, dict) and info.get("title"):
        state["title"] = str(info["title"])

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


def _invidious(url, workdir, cb, deadline=None, state=None):
    """Fetch YouTube streams through free public Invidious instances.

    Uses each instance's *proxied* `/latest_version?local=true` endpoint so the
    bytes travel through the instance's own server (Google stream URLs are
    signed for one IP — fetching them directly from our server always 403s).
    """
    vid = _youtube_id(url)
    if not vid:
        return None
    cb(3, "Trying public video mirrors…")

    for inst in _invidious_instances():
        if deadline and time.time() > deadline - 5:
            break
        try:
            data = {}
            try:
                remaining = 15 if not deadline else int(deadline - time.time())
                r = requests.get(
                    f"{inst}/api/v1/videos/{vid}",
                    headers={"User-Agent": _UA},
                    proxies=_proxies(),
                    timeout=max(4, min(15, remaining)),
                )
                if r.status_code == 200:
                    data = r.json()
                    if state is not None and data.get("title") and not state.get("title"):
                        state["title"] = str(data["title"])
            except Exception:  # noqa: BLE001 - metadata optional
                pass

            available = None
            if data:
                available = set()
                for fmt in list(data.get("formats") or []) + list(
                    data.get("formatStreams") or []
                ):
                    if fmt.get("itag"):
                        try:
                            available.add(int(fmt["itag"]))
                        except (TypeError, ValueError):
                            pass

            # best quality first: 1080p video+audio pair, then progressive
            plans = [(137, 140), (22, None), (18, None)]
            if available:
                plans = [
                    (v, a)
                    for v, a in plans
                    if v in available and (a is None or a in available)
                ]
            for vitag, aitag in plans:
                if deadline and time.time() > deadline - 8:
                    break
                path = _inv_fetch(inst, vid, vitag, aitag, workdir, cb, deadline)
                if path:
                    return path

            # HLS playlist (from metadata) — served through the instance too
            hls = data.get("hlsUrl")
            if hls:
                if hls.startswith("/"):
                    hls = inst + hls
                cb(6, "Downloading video via mirror (HLS)…")
                path = _ffmpeg_fetch(hls, workdir, deadline)
                if path:
                    return path
            _log(f"mirror {inst}: no working stream")
        except Exception as exc:  # noqa: BLE001 - dead instance, try the next one
            _log(f"mirror {inst}: {exc.__class__.__name__}: {str(exc)[:120]}")
            continue
    return None


def _inv_grab(inst, vid, itag, workdir, tag, deadline=None):
    """Download one itag through the instance's proxied endpoint."""
    if deadline and time.time() > deadline:
        return None
    url = (
        f"{inst}/latest_version?id={vid}&itag={itag}&local=true"
    )
    timeout = 45
    if deadline:
        timeout = max(8, min(45, int(deadline - time.time())))
    try:
        with requests.get(
            url,
            headers={"User-Agent": _UA},
            proxies=_proxies(),
            timeout=timeout,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype or "json" in ctype:
                return None  # error page, not media
            return _save_response(
                resp, workdir, lambda p, s: None,
                source_url=f"{inst}/dl.mp4?itag={itag}&t={tag}",
            )
    except Exception:  # noqa: BLE001
        return None


def _inv_merge(vpath, apath, workdir):
    """Combine separate video+audio streams (stream copy, no re-encode)."""
    import subprocess

    out = os.path.join(workdir, "source.mp4")
    attempts = [
        ["-c", "copy"],
        ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k"],
    ]
    for extra in attempts:
        try:
            proc = subprocess.run(
                [
                    config.ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
                    "-i", vpath, "-i", apath, *extra, out,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=300,
            )
        except Exception:  # noqa: BLE001
            continue
        if proc.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 4096:
            for f in (vpath, apath):
                try:
                    os.remove(f)
                except OSError:
                    pass
            return out
    return None


def _inv_fetch(inst, vid, itag, aitag, workdir, cb, deadline=None):
    """Fetch one plan (progressive file, or video+audio pair to merge)."""
    if deadline and time.time() > deadline:
        return None
    cb(5, f"Downloading video via mirror (itag {itag})…")
    vpath = _inv_grab(inst, vid, itag, workdir, f"v{itag}", deadline)
    if not vpath:
        return None
    if not aitag:
        # progressive itag already contains audio; adopt it as source.mp4
        final = os.path.join(workdir, "source.mp4")
        try:
            if os.path.exists(final):
                os.remove(final)
            os.replace(vpath, final)
            return final
        except OSError:
            return vpath
    apath = _inv_grab(inst, vid, aitag, workdir, f"a{aitag}", deadline)
    if not apath:
        try:
            os.remove(vpath)
        except OSError:
            pass
        return None
    cb(7, "Combining video + audio…")
    merged = _inv_merge(vpath, apath, workdir)
    if merged:
        return merged
    for f in (vpath, apath):
        try:
            os.remove(f)
        except OSError:
            pass
    return None


def _ffmpeg_fetch(url, workdir, deadline=None):
    """Grab an HLS stream with ffmpeg (stream copy — no re-encode)."""
    import subprocess

    if deadline and time.time() > deadline:
        return None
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
            timeout=(
                max(15, min(120, int(deadline - time.time())))
                if deadline
                else 600
            ),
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
