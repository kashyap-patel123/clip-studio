"""Generate Hindi header / footer / caption / hashtags with Groq AI."""
import json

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


def generate_texts(transcript, clip_title="", languages=None):
    """Return dict: header, footer, caption, hashtags_hindi, hashtags_english."""
    langs = languages or {}
    header_lang = LANG_NAMES.get(langs.get("header", "hi"), "Hindi")
    footer_lang = LANG_NAMES.get(langs.get("footer", "hi"), "Hindi")
    caption_lang = LANG_NAMES.get(langs.get("caption", "hi"), "Hindi")

    if not groq_client.is_configured():
        return dict(FALLBACK)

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
        return dict(FALLBACK)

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
