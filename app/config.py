import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")

for _d in (UPLOAD_DIR, OUTPUT_DIR):
    os.makedirs(_d, exist_ok=True)

# ---------------------------------------------------------------- defaults
# Requirement 6: UI Settings defaults
DEFAULT_SETTINGS = {
    "aspect_ratio": "1:1",          # 4:4 square
    "output_width": 1080,
    "output_height": 1080,
    "header_language": "hi",        # Hindi
    "footer_language": "hi",        # Hindi
    "subtitle_language": "en",      # English
    "caption_language": "hi",       # Hindi
    "auto_generate_overlays": True, # auto-generate Hindi header & footer
    "mirror": True,                 # horizontal flip of the video (text stays readable)
    "header_enabled": True,
    "footer_enabled": True,
    "subtitles_enabled": True,
    "mute_intervals": [],           # list of (start_sec, end_sec)
    "video_codec": "libx264",
    "crf": 18,
    "container": "mp4",
}

SUPPORTED_LANGUAGES = {
    "hi": "Hindi",
    "en": "English",
    "hinglish": "Hinglish",
}

# ---------------------------------------------------------------- groq
# Paste your key in a .env file at the project root:
#   GROQ_API_KEY=gsk_your_key_here
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:  # noqa: BLE001 - dotenv is optional
    pass

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
GROQ_CHAT_MODEL = os.environ.get("GROQ_CHAT_MODEL", "llama-3.3-70b-versatile")
GROQ_WHISPER_MODEL = os.environ.get("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")

WHISPER_LANGUAGE_CODES = {"hi": "hi", "en": "en", "hinglish": None}

# ---------------------------------------------------------------- fonts
FONT_DIR = r"C:\Windows\Fonts"
DEVANAGARI_BOLD = os.path.join(FONT_DIR, "NirmalaB.ttf")
DEVANAGARI_REGULAR = os.path.join(FONT_DIR, "Nirmala.ttf")
LATIN_BOLD = os.path.join(FONT_DIR, "arialbd.ttf")
LATIN_REGULAR = os.path.join(FONT_DIR, "arial.ttf")

# overlay geometry (1080x1080 frame)
HEADER_FONT_MAX = 62
FOOTER_FONT_MAX = 50
OVERLAY_PADDING_X = 48
OVERLAY_PADDING_Y = 24
MAX_OVERLAY_HEIGHT = 210   # never taller than this in the 1080 frame

SUBTITLE_FONT = "Arial"
SUBTITLE_FONT_SIZE = 50
