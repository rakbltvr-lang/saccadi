"""Voice messages as text, on this computer: nothing is sent to a speech service."""

import asyncio
import sys
from pathlib import Path

from saccadi.machine import run

MODEL = "large-v3-turbo"  # downloaded once, 1.6 GB; takes about as long as the recording
SECONDS = 15 * 60.0
SIZE_LIMIT = 50 * 1024**2  # hours of speech; decoded audio is held in memory
# In its own process, so the model's memory is free again afterwards.
SCRIPT = """
import sys
from faster_whisper import WhisperModel
options = {"device": "cpu", "compute_type": "int8"}
try:
    model = WhisperModel(sys.argv[1], local_files_only=True, **options)
except Exception:
    model = WhisperModel(sys.argv[1], **options)
parts, _ = model.transcribe(sys.argv[2], vad_filter=True)
print(" ".join(part.text.strip() for part in parts))
"""
_one = asyncio.Semaphore(1)  # two models at once could fill the memory


class VoiceError(Exception):
    """A recording that could not be processed, unlike one without speech."""


async def transcribe(path: Path) -> str:
    """What is said in a recording; empty when there is no speech in it."""
    if path.stat().st_size > SIZE_LIMIT:
        raise VoiceError("too large")
    async with _one:
        code, text = await run(
            sys.executable, "-I", "-c", SCRIPT, MODEL, str(path), seconds=SECONDS
        )
    if code != 0:
        raise VoiceError(f"exit code {code}")
    return text.strip()
