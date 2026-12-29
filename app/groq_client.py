"""Thin Groq API client (chat completions + audio transcription)."""
import json
import os
import re

import requests

from . import config


class GroqError(RuntimeError):
    pass


def is_configured():
    return bool(config.GROQ_API_KEY)


def _headers():
    if not is_configured():
        raise GroqError(
            "GROQ_API_KEY is not set. Set it in the environment to enable "
            "Hindi header/footer/caption generation and English subtitles."
        )
    return {
        "Authorization": f"Bearer {config.GROQ_API_KEY}",
        "Content-Type": "application/json",
    }


def chat_json(system, user, temperature=0.7, max_tokens=1200):
    """Ask Groq chat model and return a parsed JSON object."""
    payload = {
        "model": config.GROQ_CHAT_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    resp = requests.post(
        f"{config.GROQ_BASE_URL}/chat/completions",
        headers=_headers(),
        json=payload,
        timeout=90,
    )
    if resp.status_code != 200:
        raise GroqError(f"Groq chat failed ({resp.status_code}): {resp.text[:400]}")
    content = resp.json()["choices"][0]["message"]["content"]
    return _extract_json(content)


def _extract_json(content):
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            return json.loads(match.group(0))
        raise GroqError(f"Model did not return JSON: {content[:300]}")


def transcribe(audio_path, language=None):
    """Transcribe audio with Groq Whisper. Returns verbose_json dict."""
    if not is_configured():
        raise GroqError("GROQ_API_KEY is not set; cannot transcribe audio.")
    data = {
        "model": config.GROQ_WHISPER_MODEL,
        "response_format": "verbose_json",
        "timestamp_granularities[]": ["segment"],
    }
    if language:
        data["language"] = language
    with open(audio_path, "rb") as fh:
        resp = requests.post(
            f"{config.GROQ_BASE_URL}/audio/transcriptions",
            headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"},
            data=data,
            files={"file": (os.path.basename(audio_path), fh, "audio/mpeg")},
            timeout=300,
        )
    if resp.status_code != 200:
        raise GroqError(f"Groq transcription failed ({resp.status_code}): {resp.text[:400]}")
    return resp.json()
