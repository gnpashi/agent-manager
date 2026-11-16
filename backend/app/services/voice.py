"""Voice messages: the browser records audio, the manager keeps the recording
with the chat files and transcribes it with Groq's Whisper API. The agent gets
only the text; the chat shows a player and the text."""

import logging
import os
import re
import uuid
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting
from ..settings import get_settings
from .chat import chat_files_dir

log = logging.getLogger(__name__)
KEY = "groq_api_key"

# What MediaRecorder produces (Chrome/Firefox: webm/ogg opus; Safari: mp4/aac).
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}


class VoiceError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def get_key(db: Session) -> str:
    row = db.get(AppSetting, KEY)
    return crypto.decrypt(row.value) if row and row.value else ""


def save_key(db: Session, key: str) -> None:
    row = db.get(AppSetting, KEY)
    if not key:
        if row:
            db.delete(row)
    elif row:
        row.value = crypto.encrypt(key)
    else:
        db.add(AppSetting(key=KEY, value=crypto.encrypt(key)))
    db.commit()


def check_key(key: str) -> None:
    try:
        r = httpx.get(f"{get_settings().groq_api_base}/models", headers={"Authorization": f"Bearer {key}"}, timeout=15)
    except httpx.HTTPError as e:
        raise VoiceError(f"Couldn't reach Groq: {e.__class__.__name__}", 502) from None
    if r.status_code in (401, 403):
        raise VoiceError("Groq rejected this API key")
    if r.status_code >= 400:
        raise VoiceError(f"Groq answered {r.status_code}", 502)


def base_type(content_type: str) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def save_recording(agent_id: str, data: bytes, content_type: str) -> dict:
    """Keep the recording with the agent's chat files; returns its attachment."""
    ctype = base_type(content_type)
    ext = AUDIO_TYPES.get(ctype)
    if not ext:
        raise VoiceError("Unsupported audio format")
    if not data:
        raise VoiceError("The recording is empty")
    name = f"voice-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.{ext}"
    stored = f"{uuid.uuid4().hex[:12]}-{name}"
    with open(os.path.join(chat_files_dir(agent_id), stored), "wb") as f:
        f.write(data)
    return {
        "type": "audio",
        "url": f"api/agents/{agent_id}/chat/files/{stored}",
        "filename": name,
        "content_type": ctype,
        "size": len(data),
    }


def transcribe(key: str, data: bytes, filename: str, content_type: str) -> str:
    s = get_settings()
    try:
        r = httpx.post(
            f"{s.groq_api_base}/audio/transcriptions",
            headers={"Authorization": f"Bearer {key}"},
            files={"file": (filename, data, base_type(content_type))},
            data={"model": s.transcribe_model, "response_format": "json", "temperature": "0"},
            timeout=120,
        )
    except httpx.HTTPError as e:
        raise VoiceError(f"Couldn't reach the transcription service: {e.__class__.__name__}", 502) from None
    if r.status_code == 429:
        raise VoiceError("Transcription limit reached for now. Try again in a minute.", 429)
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", {}).get("message", "")
        except ValueError:
            detail = r.text[:200]
        log.warning("transcription failed: %s %s", r.status_code, detail)
        raise VoiceError(f"Transcription failed ({r.status_code})", 502)
    return re.sub(r"\s+", " ", str(r.json().get("text") or "")).strip()


def voice_message(db: Session, agent_id: str, data: bytes, content_type: str) -> dict:
    key = get_key(db)
    if not key:
        raise VoiceError("Voice messages aren't set up. The admin can add a Groq API key in Settings.", 503)
    att = save_recording(agent_id, data, content_type)
    try:
        text = transcribe(key, data, att["filename"], content_type)
    except VoiceError:
        os.remove(os.path.join(chat_files_dir(agent_id), att["url"].rsplit("/", 1)[1]))
        raise
    if not text:
        os.remove(os.path.join(chat_files_dir(agent_id), att["url"].rsplit("/", 1)[1]))
        raise VoiceError("No speech was heard in the recording")
    return {"attachment": att, "transcript": text}
