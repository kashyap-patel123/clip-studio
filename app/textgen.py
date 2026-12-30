"""Generate header / footer / caption / hashtags — Groq AI when configured,
pure-Python templates from the video title/keywords otherwise."""
import json
import re

from . import config, groq_client

LANG_NAMES = {"hi": "Hindi", "en": "English", "hinglish": "Hinglish (Romanised Hindi)"}

FALLBACK = {
    "header": "यह क्लिप आपको हैरान कर देगी!",
    "footer": "लाइक करें · शेयर करें · फॉलो करें",
    "caption": "इस शानदार पल को देखें और अपने दोस्तों के साथ ज़रूर शेयर करें।",
    "hashtags_hindi": ["#वीडियो", "#वायरल", "#हिंदी"],
    "hashtags_english": ["#viral", "#trending", "#reels"],
    "source": "fallback",
}

_STOP_EN = set(
    """a an the and or but if then of to in on at for with from by as is are was
    were be been being this that these those it its he she they we you i my your
    his her our their not no so than too very can will just about into over
    under again more most some such only own same dont dont re ve ll m im""".split()
)
_STOP_HI = set(
    "के की का और में से है यह वह कि को पर एक तो भी नहीं था थे हो गया गई कर "
    "रहा रही सकते बाद पहले लिए सभी अपने अपनी हम आप मैं तुम वो इस उस उन जो "
    "क्या कैसे कब कहाँ क्यों".split()
)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']{2,}|[\u0900-\u097F]{3,}")
_NOISE_NAME_RE = re.compile(
    r"\b(IMG|VID|PXL|MVI|DSC|MVIMG|Screenshot|WP|VIDEО)[-_\d]*", re.I
)


def _keywords(title, transcript="", limit=6):
    """Top keywords from title+transcript (title words win ties)."""
    words = _WORD_RE.findall(f"{title or ''} {transcript or ''}")
    counts, first = {}, {}
    for i, w in enumerate(words):
        lw = w.lower()
        if lw in _STOP_EN or w in _STOP_HI:
            continue
        counts[w] = counts.get(w, 0) + 1
        first.setdefault(w, i)
    ranked = sorted(counts, key=lambda w: (-counts[w], first[w]))
    out, seen = [], set()
    for w in ranked:
        lw = w.lower()
        if lw in seen:
            continue
        seen.add(lw)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def _topic(title, limit=38):
    t = str(title or "")
    t = _NOISE_NAME_RE.sub(" ", t)
    t = re.sub(r"\b\d{6,}\b", " ", t)  # long digit runs (dates, ids)
    t = re.sub(
        r"\.(?:mp4|mov|mkv|webm|m4v|avi|3gp|flv|mp3|jpg|jpeg|png|gif|webp)$",
        "",
        t,
        flags=re.I,
    )
    t = re.sub(r"[^\w\u0900-\u097F\s&'-]", " ", t)
    t = re.sub(r"[_]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—·")
    if len(t) < 3:
        return ""
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" -–—") + "…"
    return t


def template_texts(transcript="", clip_title="", languages=None):
    """Pure-Python copy: title/keyword-driven, deterministic, per language."""
    langs = languages or {}
    hl = langs.get("header", "hi")
    fl = langs.get("footer", "hi")
    cl = langs.get("caption", "hi")

    topic = _topic(clip_title)
    if not topic:
        # filename was useless (IMG_1234…) and no title — fall back to static
        return dict(FALLBACK)

    kws = _keywords(clip_title, transcript)
    seed = sum(ord(c) for c in clip_title) % 3  # deterministic variety
    excerpt = re.sub(r"\s+", " ", (transcript or "")).strip()[:140]

    headers = {
        "hi": [
            f"{topic} — एक नज़र में पूरी कहानी!",
            f"{topic}: ये देखकर चौंक जाएंगे!",
            f"{topic} का सबसे दमदार पल!",
        ],
        "en": [
            f"{topic} — the moment you can't miss!",
            f"Watch: {topic}!",
            f"{topic} — this is the one!",
        ],
        "hinglish": [
            f"{topic} — bas ek nazar mein!",
            f"{topic} dekh kar reh jayenge!",
            f"{topic} ka sabse strong pal!",
        ],
    }
    footers = {
        "hi": [
            "लाइक करें · शेयर करें · फॉलो करें",
            "अच्छा लगा तो शेयर ज़रूर करें!",
            "रोज़ ऐसे ही क्लिप्स के लिए फ़ॉलो करें",
        ],
        "en": [
            "Like · Share · Follow for more!",
            "Follow for daily clips like this!",
            "Share this with someone who needs it!",
        ],
        "hinglish": [
            "Like karo · Share karo · Follow zaroor karo!",
            "Roz aise clips ke liye follow karo!",
            "Isko share karo doston ke saath!",
        ],
    }
    header = (headers.get(hl) or headers["hi"])[seed][:60]
    footer = (footers.get(fl) or footers["hi"])[seed][:70]

    if cl == "en":
        lines = [f"{topic} — {excerpt}…" if excerpt else f"{topic} — watch till the end."]
        lines.append("Like & follow for more such clips.")
    elif cl == "hinglish":
        lines = [f"{topic} — {excerpt}" if excerpt else f"{topic} — end tak dekho."]
        lines.append("Aise aur clips ke liye follow karo.")
    else:
        lines = [f"{topic} का यह शानदार पल देखिए।"]
        if excerpt:
            lines.append(excerpt + ("…" if len(transcript or "") > 140 else ""))
        lines.append("ऐसे ही मज़ेदार क्लिप्स के लिए फ़ॉलो करें।")
    caption = "\n".join(lines)

    eng = []
    for w in kws:
        t = re.sub(r"[^A-Za-z0-9]", "", w)
        if len(t) >= 3 and ("#" + t.lower()) not in eng:
            eng.append("#" + t.lower())
    for pad in ("#viral", "#trending", "#reels", "#shorts", "#video", "#foryou"):
        if len(eng) >= 6:
            break
        if pad not in eng:
            eng.append(pad)

    hi_tags = ["#वीडियो", "#वायरल", "#हिंदी", "#ट्रेंडिंग", "#मज़ेदार", "#क्लिप"]
    for w in _WORD_RE.findall(clip_title or ""):
        if len(hi_tags) >= 6:
            break
        if re.fullmatch(r"[\u0900-\u097F]{3,}", w) and ("#" + w) not in hi_tags:
            hi_tags.append("#" + w)

    return {
        "header": header,
        "footer": footer,
        "caption": caption,
        "hashtags_hindi": hi_tags[:6],
        "hashtags_english": eng[:6],
        "source": "template",
    }


def generate_texts(transcript, clip_title="", languages=None):
    """Return dict: header, footer, caption, hashtags_hindi, hashtags_english."""
    langs = languages or {}
    header_lang = LANG_NAMES.get(langs.get("header", "hi"), "Hindi")
    footer_lang = LANG_NAMES.get(langs.get("footer", "hi"), "Hindi")
    caption_lang = LANG_NAMES.get(langs.get("caption", "hi"), "Hindi")

    if not groq_client.is_configured():
        return template_texts(transcript, clip_title, langs)

    excerpt = (transcript or "").strip()
    if len(excerpt) > 2500:
        excerpt = excerpt[:2500] + " ..."
    if not excerpt:
        excerpt = "(no transcript available - describe a generic engaging short video post)"

    system = (
        "You are a viral short-form video copywriter for Indian social media. "
        "You write catchy, natural, non-clickbait-deceptive copy."
    )
    user = (
        f"Clip transcript:\n{excerpt}\n\n"
        f"(Optional clip topic: {clip_title or 'n/a'})\n\n"
        f"Write social media text for this clip. All values must be strings except hashtags "
        f"(arrays of strings). Rules:\n"
        f'1. "header": short catchy on-video headline, written in {header_lang} '
        f"(Devanagari if Hindi), max 60 characters, no quotes/emojis.\n"
        f'2. "footer": short call-to-action line in {footer_lang}, max 70 characters, no quotes/emojis.\n'
        f'3. "caption": social media caption in {caption_lang}, 1-3 lines, engaging.\n'
        f'4. "hashtags_hindi": 4-6 hashtags in Hindi (Devanagari, with #).\n'
        f'5. "hashtags_english": 4-6 hashtags in English (with #).\n'
        f"Return ONLY a JSON object with keys: header, footer, caption, "
        f"hashtags_hindi, hashtags_english."
    )

    try:
        data = groq_client.chat_json(system, user, temperature=0.8)
    except Exception:
        return template_texts(transcript, clip_title, langs)

    def _s(v, default):
        if isinstance(v, str) and v.strip():
            return v.strip().strip('"')
        return default

    def _tags(v, default):
        if isinstance(v, list):
            tags = [str(t).strip() for t in v if str(t).strip()]
            tags = [t if t.startswith("#") else "#" + t for t in tags]
            if tags:
                return tags[:8]
        return list(default)

    return {
        "header": _s(data.get("header"), FALLBACK["header"]),
        "footer": _s(data.get("footer"), FALLBACK["footer"]),
        "caption": _s(data.get("caption"), FALLBACK["caption"]),
        "hashtags_hindi": _tags(data.get("hashtags_hindi"), FALLBACK["hashtags_hindi"]),
        "hashtags_english": _tags(
            data.get("hashtags_english"), FALLBACK["hashtags_english"]
        ),
        "source": "groq",
    }


def save_caption(path, texts):
    lines = [
        texts["caption"],
        "",
        " ".join(texts["hashtags_hindi"]),
        " ".join(texts["hashtags_english"]),
    ]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    with open(path + ".json", "w", encoding="utf-8") as fh:
        json.dump(texts, fh, ensure_ascii=False, indent=2)
