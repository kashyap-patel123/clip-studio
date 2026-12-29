"""English subtitle (ASS) generation with burn-in positioning above the footer."""
from . import config


def _ts(seconds):
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _escape(text):
    return (
        text.replace("\\", "/")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\n", "\\N")
        .strip()
    )


def segments_to_cues(verbose_json):
    """Normalise whisper verbose_json into [{start, end, text}]."""
    cues = []
    for seg in verbose_json.get("segments", []) or []:
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start + 1.0))
        if end <= start:
            end = start + 1.0
        cues.append({"start": start, "end": end, "text": text})

    # merge very short cues with the next one for readability
    merged = []
    for cue in cues:
        if merged and cue["start"] - merged[-1]["end"] < 0.3 and (
            (cue["end"] - cue["start"]) < 0.8
            or (merged[-1]["end"] - merged[-1]["start"]) < 0.8
        ):
            merged[-1]["end"] = cue["end"]
            merged[-1]["text"] += " " + cue["text"]
        else:
            merged.append(dict(cue))
    return merged


def build_ass(cues, path, footer_height=0, play_w=1080, play_h=1080):
    """Write an ASS file. Subtitles sit above the bottom overlay."""
    margin_v = int(footer_height) + 28
    header = f"""[Script Info]
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {play_w}
PlayResY: {play_h}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{config.SUBTITLE_FONT},{config.SUBTITLE_FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H00101010,&H78000000,-1,0,0,0,100,100,0,0,1,3,1,2,70,70,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for cue in cues:
        lines.append(
            f"Dialogue: 0,{_ts(cue['start'])},{_ts(cue['end'])},Default,,0,0,0,,"
            f"{_escape(cue['text'])}\n"
        )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(lines))
    return path
