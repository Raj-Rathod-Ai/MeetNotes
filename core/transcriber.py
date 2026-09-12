import os
import re
import json
import subprocess
import shutil
from pathlib import Path
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor
import requests

from utils.audio_processor import FFMPEG_EXE, get_audio_duration_seconds

SUPADATA_API_BASE = "https://api.supadata.ai/v1"

SARVAM_ENDPOINT = "https://api.sarvam.ai/speech-to-text-translate"
SARVAM_CHUNK_LIMIT_SEC = 25

_faster_whisper_model = None

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
}


def extract_video_id(url_or_id: str) -> Optional[str]:
    """Extract clean 11-char YouTube video ID from various URL formats."""
    raw = url_or_id.strip()
    if len(raw) == 11 and not ("/" in raw or "." in raw or "?" in raw or "=" in raw):
        return raw

    patterns = [
        r"(?:v=|\/v\/|embed\/)([0-9A-Za-z_-]{11})",
        r"youtu\.be\/([0-9A-Za-z_-]{11})",
        r"shorts\/([0-9A-Za-z_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, raw)
        if match and len(match.group(1)) == 11:
            return match.group(1)
            
    # Fallback to query param extraction
    if "v=" in raw:
        part = raw.split("v=")[1].split("&")[0].split("?")[0]
        if len(part) == 11:
            return part

    return None


def fetch_innertube_captions(video_id: str) -> Optional[str]:
    """Direct InnerTube caption extraction bypassing datacenter IP blocks."""
    try:
        url = f"https://www.youtube.com/watch?v={video_id}"
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=10)
        if not resp.ok:
            return None

        html = resp.text
        match = re.search(r'"captionTracks":\s*(\[.*?\])', html)
        if not match:
            return None

        tracks = json.loads(match.group(1))
        if not tracks:
            return None

        # Pick first available caption track (English or Hindi preferred)
        track_url = None
        for t in tracks:
            lang = t.get("languageCode", "").lower()
            if "en" in lang or "hi" in lang:
                track_url = t.get("baseUrl")
                break
        if not track_url:
            track_url = tracks[0].get("baseUrl")

        if track_url:
            c_resp = requests.get(track_url, headers=BROWSER_HEADERS, timeout=10)
            if c_resp.ok:
                # Strip XML tags
                text = re.sub(r"<[^>]+>", " ", c_resp.text)
                text = re.sub(r"&amp;", "&", text)
                text = re.sub(r"&quot;", '"', text)
                text = re.sub(r"&#39;", "'", text)
                text = re.sub(r"\s+", " ", text).strip()
                if len(text) > 50:
                    return text
    except Exception as e:
        print(f"InnerTube direct scraper note: {e}")
    return None


def fetch_supadata_transcript(url_or_id: str) -> Optional[str]:
    """
    Fetch YouTube transcript via Supadata proxy API.
    Routes around datacenter IP blocks (Streamlit Cloud, AWS, etc.).
    Requires SUPADATA_API_KEY env var — free tier: 100 requests/month.
    Sign up at: https://dash.supadata.ai?plan=free
    """
    api_key = (os.getenv("SUPADATA_API_KEY") or "").strip()
    if not api_key:
        return None

    # Build the full YouTube URL if a bare video ID was passed
    raw = url_or_id.strip()
    if not raw.startswith("http"):
        youtube_url = f"https://www.youtube.com/watch?v={raw}"
    else:
        youtube_url = raw

    try:
        resp = requests.get(
            f"{SUPADATA_API_BASE}/transcript",
            params={"url": youtube_url},
            headers={"x-api-key": api_key},
            timeout=20,
        )
        if not resp.ok:
            print(f"Supadata API error {resp.status_code}: {resp.text[:200]}")
            return None

        data = resp.json()
        content = data.get("content", [])
        if not content:
            return None

        # content is a list of {text, offset, duration, lang} dicts
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(item.get("text", ""))
            elif isinstance(item, str):
                parts.append(item)
        text = " ".join(filter(None, parts)).strip()
        if text and len(text) > 50:
            print(f"Supadata: retrieved {len(text)} chars for {youtube_url}")
            return text
    except Exception as e:
        print(f"Supadata transcript fetch error: {e}")
    return None


def fetch_youtube_captions(url_or_id: str) -> Optional[str]:
    """
    Attempt instant multi-lingual caption extraction from YouTube.
    Strategy 0 (Supadata proxy) → Strategy 1 (YouTubeTranscriptApi) → Strategy 2 (InnerTube scraper).
    Supadata is the most reliable path on cloud datacenter IPs (Streamlit Cloud, etc.).
    """
    video_id = extract_video_id(url_or_id)
    if not video_id:
        return None

    # Strategy 0: Supadata proxy API — bypasses datacenter IP blocks
    supadata_text = fetch_supadata_transcript(url_or_id)
    if supadata_text and len(supadata_text) > 50:
        return supadata_text

    # Strategy 1: YouTube Transcript API with multi-lingual language codes
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        ytt = YouTubeTranscriptApi()
        
        # Try fetching with multi-language list
        supported_langs = ["en", "hi", "en-US", "en-GB", "es", "fr", "de", "auto"]
        try:
            snippets = ytt.fetch(video_id, languages=supported_langs)
            parts = [s.text if hasattr(s, "text") else s.get("text", "") for s in snippets]
            text = " ".join(parts).strip()
            if text and len(text) > 50:
                return text
        except Exception:
            pass

        # If direct fetch fails, iterate through available transcript list
        transcript_list = ytt.list(video_id=video_id)
        for candidate in transcript_list:
            fetched = candidate.fetch()
            parts = []
            for item in fetched:
                if hasattr(item, "text"):
                    parts.append(str(item.text))
                elif isinstance(item, dict) and "text" in item:
                    parts.append(str(item["text"]))
            text = " ".join(parts).strip()
            if text and len(text) > 50:
                return text
    except Exception as e:
        print(f"YouTubeTranscriptApi info for {video_id}: {e}")

    # Strategy 2: Direct InnerTube HTML Caption Track Scraper
    direct_text = fetch_innertube_captions(video_id)
    if direct_text and len(direct_text) > 50:
        return direct_text

    return None


def get_faster_whisper(model_size: str = "tiny"):
    """
    Initialize high-speed CTranslate2 Whisper model in INT8 mode strictly constrained
    to 1 thread and 1 worker to operate under 120MB RAM.
    """
    global _faster_whisper_model
    if _faster_whisper_model is None:
        try:
            from faster_whisper import WhisperModel
            target_model = model_size or os.getenv("WHISPER_MODEL", "tiny")
            _faster_whisper_model = WhisperModel(
                target_model,
                device="cpu",
                compute_type="int8",
                cpu_threads=1,
                num_workers=1,
            )
        except Exception:
            _faster_whisper_model = None
    return _faster_whisper_model


def transcribe_fast_whisper(chunk_path: str, model_name: str = "tiny") -> str:
    """Ultra-low RAM 1-thread transcription using CTranslate2 INT8."""
    if not os.path.exists(chunk_path):
        return ""

    model = get_faster_whisper(model_name)
    if model is not None:
        try:
            segments, _ = model.transcribe(
                chunk_path,
                beam_size=1,
                language="en",
                vad_filter=True,
            )
            return " ".join(segment.text for segment in segments).strip()
        except Exception as e:
            print(f"Faster-Whisper error: {e}")
    return ""


def _send_sarvam_slice(slice_data: tuple) -> str:
    """Helper for parallel Sarvam API requests."""
    temp_file, headers, model_tag = slice_data
    try:
        with open(temp_file, "rb") as stream:
            resp = requests.post(
                SARVAM_ENDPOINT,
                headers=headers,
                files={"file": (os.path.basename(temp_file), stream, "audio/wav")},
                data={"model": model_tag, "with_diarization": "false"},
                timeout=90,
            )
        if resp.ok:
            return resp.json().get("transcript", "")
    except Exception:
        pass
    finally:
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError:
                pass
    return ""


def transcribe_sarvam_parallel(chunk_path: str) -> str:
    """Send slices to Sarvam in parallel worker threads for 5x faster translation."""
    if not os.path.exists(chunk_path):
        return ""

    api_key = os.getenv("SARVAM_API_KEY")
    if not api_key:
        raise ValueError("SARVAM_API_KEY is required for Hinglish transcription. Set it in .env")

    model_tag = os.getenv("SARVAM_STT_MODEL", "saaras:v2.5")
    duration = get_audio_duration_seconds(chunk_path)
    window_sec = SARVAM_CHUNK_LIMIT_SEC

    slice_tasks = []
    headers = {"api-subscription-key": api_key}
    num_slices = int(duration // window_sec) + (1 if duration % window_sec > 0 else 0)

    for idx in range(num_slices):
        start_sec = idx * window_sec
        temp_file = f"{chunk_path}_sv_slice_{idx}.wav"
        cmd = [
            FFMPEG_EXE,
            "-y",
            "-ss", str(start_sec),
            "-t", str(window_sec),
            "-i", chunk_path,
            "-c", "copy",
            temp_file
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        slice_tasks.append((temp_file, headers, model_tag))

    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(_send_sarvam_slice, slice_tasks))

    return " ".join(filter(None, results)).strip()


def transcribe_all(chunks: List[str], language: str = "english", model_name: Optional[str] = None, source_url: Optional[str] = None) -> str:
    """High-speed transcription pipeline with caption-first fast-path."""
    if source_url and ("youtube.com" in source_url or "youtu.be" in source_url):
        instant_text = fetch_youtube_captions(source_url)
        if instant_text and len(instant_text) > 100:
            return instant_text

    results = []
    is_hinglish = language.lower().strip() == "hinglish"

    for chunk in chunks:
        if not os.path.exists(chunk):
            continue
        if is_hinglish:
            text = transcribe_sarvam_parallel(chunk)
        else:
            text = transcribe_fast_whisper(chunk, model_name=model_name or "tiny")
        if text:
            results.append(text)

    return " ".join(results).strip()
