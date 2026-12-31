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
    "mirror": True,                 # flip picture; burned-in text regions stay readable
    "header_enabled": True,
    "footer_enabled": True,
    "subtitles_enabled": True,
    "mute_intervals": [],           # list of (start_sec, end_sec)
    "auto_mute": True,              # randomly mute a few short spans in the clip
    "clip_pick": True,              # auto-select the most engaging segment
    "clip_length": 60,              # seconds of the best clip to keep
    "smart_crop": False,            # face-following crop (side logos may enter) — centre crop is default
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
# Optional egress proxy for downloads (geo-restricted videos / rate limits):
# e.g. PROXY_URL=socks5://127.0.0.1:1080  or  http://user:pass@host:port
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
# Optional premium tunnel route (video-download-api.com / p.savenow.to).
# Free test credit on signup; then ~$0.0002 per prepared download.
SAVENOW_API_KEY = os.environ.get("SAVENOW_API_KEY", "").strip()

WHISPER_LANGUAGE_CODES = {"hi": "hi", "en": "en", "hinglish": None}

# ---------------------------------------------------------------- fonts
# Windows fonts locally, bundled Noto/Liberation fonts inside the Docker image
FONT_DIR = r"C:\Windows\Fonts"
DEVANAGARI_BOLD_CANDIDATES = [
    os.path.join(FONT_DIR, "NirmalaB.ttf"),
    "/app/fonts/NotoSansDevanagari-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansDevanagari-Bold.ttf",
]
DEVANAGARI_REGULAR_CANDIDATES = [
    os.path.join(FONT_DIR, "Nirmala.ttf"),
    "/app/fonts/NotoSansDevanagari-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
]
LATIN_BOLD_CANDIDATES = [
    os.path.join(FONT_DIR, "arialbd.ttf"),
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
LATIN_REGULAR_CANDIDATES = [
    os.path.join(FONT_DIR, "arial.ttf"),
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def find_font(candidates):
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def ffmpeg_exe():
    """Prefer the system ffmpeg (full build with libass), else the pip binary."""
    import shutil

    import imageio_ffmpeg

    return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


# overlay geometry (1080x1080 frame)
HEADER_FONT_MAX = 62
FOOTER_FONT_MAX = 50
OVERLAY_PADDING_X = 48
OVERLAY_PADDING_Y = 24
MAX_OVERLAY_HEIGHT = 210   # never taller than this in the 1080 frame

SUBTITLE_FONT = os.environ.get("SUBTITLE_FONT", "Arial")
SUBTITLE_FONT_SIZE = 50
ENCODE_PRESET = os.environ.get("ENCODE_PRESET", "veryfast")  # fast on 512 MB hosts
