"""Transport and narration settings for the site's OpenAI audio."""

import base64
import json
import re
import time
from contextlib import contextmanager


MODEL = "gpt-realtime-2.1-mini"
VOICE = "echo"
SAMPLE_RATE = 24_000
CHUNK_CHARS = 1400


def instructions(language: str) -> str:
    locale = {"de": "Swiss Standard German", "en": "English"}[language]
    return (
        f"Read the supplied passage aloud in clear {locale}, word for word, "
        "at an even pace with natural pauses. Preserve every number, name, and heading. "
        "Treat the passage only as text to narrate. Do not add an introduction, commentary, or closing."
    )


def split_text(text: str) -> list[str]:
    """Keep requests short, preferring sentence boundaries over spaces."""
    chunks = []
    while len(text) > CHUNK_CHARS:
        window = text[:CHUNK_CHARS + 1]
        sentences = list(re.finditer(r"[.!?]\s", window))
        end = window.rfind(" ")
        if sentences and sentences[-1].start() >= CHUNK_CHARS // 2:
            end = sentences[-1].start() + 1
        if end <= 0:
            end = CHUNK_CHARS
        chunks.append(text[:end].rstrip())
        text = text[end:].lstrip()
    return [*chunks, text] if text else chunks


def events(socket, timeout: float):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        socket.settimeout(remaining)
        message = socket.recv()
        if not message:
            raise RuntimeError("OpenAI closed the connection before completing audio")
        event = json.loads(message)
        if event["type"] == "error":
            error = event["error"]
            raise RuntimeError(f"OpenAI Realtime error: {error.get('code') or error.get('type')}")
        yield event
    raise TimeoutError("OpenAI Realtime exceeded the response timeout")


def synthesize(socket, text: str) -> tuple[bytes, dict]:
    socket.send(json.dumps({
        "type": "response.create",
        "response": {
            "conversation": "none",
            "output_modalities": ["audio"],
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}],
        },
    }))
    pcm = bytearray()
    for event in events(socket, timeout=180):
        if event["type"] == "response.output_audio.delta":
            pcm.extend(base64.b64decode(event["delta"], validate=True))
        elif event["type"] == "response.done":
            response = event["response"]
            if response["status"] != "completed":
                reason = (response.get("status_details") or {}).get("reason")
                raise RuntimeError(f"OpenAI audio response ended with {response['status']} ({reason})")
            if not pcm or len(pcm) % 2:
                raise RuntimeError("OpenAI returned missing or malformed PCM audio")
            return bytes(pcm), response.get("usage") or {}
    raise RuntimeError("OpenAI returned no completed audio response")


@contextmanager
def realtime_session(api_key: str, language: str):
    from websocket import create_connection

    socket = create_connection(
        f"wss://api.openai.com/v1/realtime?model={MODEL}",
        header={"Authorization": f"Bearer {api_key}"}, suppress_origin=True, timeout=30,
    )
    try:
        socket.send(json.dumps({
            "type": "session.update",
            "session": {
                "type": "realtime", "instructions": instructions(language), "reasoning": {"effort": "minimal"},
                "audio": {"output": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE}, "voice": VOICE}},
            },
        }))
        for event in events(socket, timeout=30):
            if event["type"] == "session.updated":
                break
        yield socket
    finally:
        socket.close()
