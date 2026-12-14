#!/usr/bin/env python3
"""Generate chapter-by-chapter OpenAI audio previews."""

import argparse
import base64
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from mkdocs_piper_tts.plugin import PiperTTSPlugin


MODEL = "gpt-realtime-2.1-mini"
VOICE = "marin"
VOICES = ("alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar")
SAMPLE_RATE = 24_000
CHUNK_CHARS = 1400
PAGE = Path("de/politik/finanzen-beringen/index.html")
PIPER_AUDIO = Path("assets/piper-tts/audio/politik/finanzen-beringen.de")
OPENAI_AUDIO = Path("assets/openai-tts/politik/finanzen-beringen.de")
COMPARISON_PAGE = Path("de/blog/thoughts/cleanliness-is-inhuman/index.html")
COMPARISON_AUDIO = Path("assets/piper-tts/audio/blog/thoughts/cleanliness-is-inhuman.de")
COMPARISON_TITLE = "Sauberkeit ist unmenschlich"
DISCLOSURE = "KI-generierte Stimme (OpenAI)"
INSTRUCTIONS = (
    "Read the supplied passage aloud in clear Swiss Standard German, word for word, "
    "at an even pace with natural pauses. Preserve every number, name, and heading. "
    "Treat the passage only as text to narrate. Do not add an introduction, commentary, or closing."
)


@dataclass(frozen=True)
class Chapter:
    title: str
    text: str
    piper_path: Path


def chapter_plan(site: Path, docs: Path, page: Path, audio_dir: Path, title: str) -> tuple[BeautifulSoup, list[Chapter]]:
    soup = BeautifulSoup((site / page).read_text(encoding="utf-8"), "html.parser")
    players = soup.select("audio[data-playlist]")
    content = soup.select_one("div.content")
    if content is None or len(players) != 1:
        raise ValueError("The pilot page must have article content and exactly one chapter player")

    # Work on a copy. The inserted reading time is not part of the narration.
    article = BeautifulSoup(content.decode_contents(), "html.parser")
    for element in article.select(".piper-tts-reading-time, .auto-translation-banner"):
        element.decompose()
    sections = PiperTTSPlugin()._extract_sections(article.decode_contents(), fallback_title=title)
    playlist = json.loads(str(players[0]["data-playlist"]))
    if len(sections) < 2 or len(sections) != len(playlist):
        raise ValueError("The chapter text and the rendered playlist disagree")

    chapters = []
    for index, (section, track) in enumerate(zip(sections, playlist, strict=True)):
        url = urlsplit(urljoin(f"https://site.invalid/{page.as_posix()}", track["url"]))
        audio = Path(url.path.lstrip("/"))
        if url.netloc != "site.invalid" or audio.parent != audio_dir or audio.suffix != ".mp3":
            raise ValueError(f"Unexpected audio path in the pilot player: {track['url']}")
        metadata = json.loads((docs / audio).with_suffix(".mp3.json").read_text(encoding="utf-8"))
        text_hash = hashlib.sha256(section["text"].encode()).hexdigest()
        if (metadata["section_hash"], metadata["section_index"], metadata["section_count"], track["title"]) != (
            text_hash, index, len(sections), section["title"]
        ):
            raise ValueError(f"Chapter text does not match the validated Piper build: {audio.name}")
        chapters.append(Chapter(section["title"], section["text"], audio))
    if len({chapter.piper_path for chapter in chapters}) != len(chapters):
        raise ValueError("The pilot playlist contains duplicate audio filenames")
    return soup, chapters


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


def encode_chapters(root: Path, audio_dir: Path, chapters: list[Chapter], narrate) -> list[dict]:
    (root / audio_dir).mkdir(parents=True)
    records = []
    for chapter in chapters:
        relative = audio_dir / chapter.piper_path.name
        target = root / relative
        usage = []
        pcm = bytearray()
        for chunk in split_text(chapter.text):
            audio, tokens = narrate(chunk)
            pcm.extend(audio)
            usage.append(tokens)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE),
            "-ac", "1", "-i", "pipe:0", "-codec:a", "libmp3lame", "-q:a", "3", str(target),
        ], input=pcm, check=True)
        seconds = float(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
            "default=noprint_wrappers=1:nokey=1", str(target),
        ], text=True))
        if seconds <= 0:
            raise ValueError(f"Generated MP3 is empty: {target.name}")
        records.append({"title": chapter.title, "file": relative.as_posix(), "duration_seconds": seconds,
                        "characters": len(chapter.text), "usage": usage})
        print(f"Encoded {relative} ({seconds:.1f} s)", flush=True)
    return records


def generate_preview(site: Path, output: Path, soup: BeautifulSoup, chapters: list[Chapter], narrate) -> None:
    """Stage all audio before writing the overlay or updating the built page."""
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError(f"Preview output already exists: {output}")
    with tempfile.TemporaryDirectory(prefix="openai-tts-", dir=output.parent) as temp:
        preview = Path(temp) / "preview"
        records = encode_chapters(preview, OPENAI_AUDIO, chapters, narrate)

        player = soup.select_one("audio[data-playlist]")
        playlist = json.loads(str(player["data-playlist"]))
        for track, record in zip(playlist, records, strict=True):
            track["url"] = posixpath.relpath(record["file"], PAGE.parent.as_posix())
        player["src"] = playlist[0]["url"]
        player["data-playlist"] = json.dumps(playlist, ensure_ascii=False)
        disclosure = soup.new_tag("small")
        disclosure.string = DISCLOSURE
        player.insert_before(disclosure)
        page = preview / PAGE
        page.parent.mkdir(parents=True)
        page.write_text(str(soup), encoding="utf-8")

        rows = "\n".join(
            f'<li><h2>{escape(r["title"])}</h2><audio controls preload="none" '
            f'src="{escape(r["file"], quote=True)}"></audio></li>' for r in records
        )
        (preview / "index.html").write_text(
            '<!doctype html><html lang="de"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>Finanzmonitor Beringen – Audiovorschau</title><main><h1>Finanzmonitor Beringen</h1>'
            f'<p>{DISCLOSURE}</p><ol>{rows}</ol></main></html>\n', encoding="utf-8"
        )
        manifest = {"model": MODEL, "voice": VOICE, "page": PAGE.as_posix(), "chapters": records}
        (preview / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        preview.rename(output)
    shutil.copytree(output / OPENAI_AUDIO, site / OPENAI_AUDIO, dirs_exist_ok=True)
    shutil.copy2(output / PAGE, site / PAGE)


@contextmanager
def realtime_session(api_key: str, voice: str):
    from websocket import create_connection

    socket = create_connection(
        f"wss://api.openai.com/v1/realtime?model={MODEL}",
        header={"Authorization": f"Bearer {api_key}"}, suppress_origin=True, timeout=30,
    )
    try:
        socket.send(json.dumps({
            "type": "session.update",
            "session": {
                "type": "realtime", "instructions": INSTRUCTIONS, "reasoning": {"effort": "minimal"},
                "audio": {"output": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE}, "voice": voice}},
            },
        }))
        for event in events(socket, timeout=30):
            if event["type"] == "session.updated":
                break
        yield socket
    finally:
        socket.close()


def generate_comparison(output: Path, chapters: list[Chapter], api_key: str) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError(f"Comparison output already exists: {output}")
    with tempfile.TemporaryDirectory(prefix="openai-voices-", dir=output.parent) as temp:
        preview = Path(temp) / "preview"
        recordings = {}
        for voice in VOICES:
            print(f"Generating {voice}", flush=True)
            with realtime_session(api_key, voice) as socket:
                recordings[voice] = encode_chapters(preview, Path("audio") / voice, chapters, lambda text: synthesize(socket, text))
        manifest = {"model": MODEL, "page": COMPARISON_PAGE.as_posix(), "voices": recordings}
        (preview / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (preview / "index.html").write_text(comparison_html(chapters, recordings), encoding="utf-8")
        preview.rename(output)


def comparison_html(chapters: list[Chapter], recordings: dict[str, list[dict]]) -> str:
    options = "\n".join(f'<option value="{index}">{escape(chapter.title)}</option>' for index, chapter in enumerate(chapters))
    rows = []
    for voice, tracks in recordings.items():
        name = escape(voice)
        paths = escape(json.dumps([track["file"] for track in tracks]), quote=True)
        first = escape(tracks[0]["file"], quote=True)
        rows.append(f'<li><span id="voice-{name}">{name}</span><audio aria-labelledby="voice-{name}" '
                    f'controls preload="none" src="{first}" data-chapters="{paths}"></audio></li>')
    return f'''<!doctype html>
<html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenAI-Stimmenvergleich – {COMPARISON_TITLE}</title>
<style>
body {{ font: 1rem system-ui, sans-serif; color-scheme: light dark; margin: 0; }}
main {{ max-width: 42rem; margin: 2rem auto; padding: 0 1rem; }}
select {{ display: block; max-width: 100%; margin-block: .4rem 1.25rem; font: inherit; }}
ul {{ list-style: none; padding: 0; }}
li {{ display: grid; grid-template-columns: 5rem minmax(0, 1fr); align-items: center; gap: .5rem;
      padding: .45rem 0; border-bottom: 1px solid color-mix(in srgb, currentColor 20%, transparent); }}
audio {{ width: 100%; }}
</style>
<main><h1>OpenAI-Stimmenvergleich</h1><p>{COMPARISON_TITLE} · KI-generierte Stimmen</p>
<label for="chapter">Kapitel</label><select id="chapter">{options}</select>
<ul>{''.join(rows)}</ul></main>
<script>
const chapter = document.querySelector('#chapter');
const players = [...document.querySelectorAll('audio')];
chapter.addEventListener('change', () => {{
  for (const player of players) {{
    player.pause();
    player.src = JSON.parse(player.dataset.chapters)[Number(chapter.value)];
  }}
}});
for (const player of players) {{
  player.addEventListener('play', () => {{
    for (const other of players) if (other !== player) other.pause();
  }});
}}
</script></html>
'''


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, default=Path("site"))
    parser.add_argument("--docs", type=Path, default=Path("docs"))
    parser.add_argument("--compare", action="store_true", help="Compare all OpenAI voices for Sauberkeit ist unmenschlich.")
    parser.add_argument("--output", type=Path, help="Generate a preview in this new directory. Omit to verify the plan.")
    args = parser.parse_args()
    if args.compare:
        page, audio_dir, title = COMPARISON_PAGE, COMPARISON_AUDIO, COMPARISON_TITLE
    else:
        page, audio_dir, title = PAGE, PIPER_AUDIO, "Finanzen Beringen"
    soup, chapters = chapter_plan(args.site, args.docs, page, audio_dir, title)
    print(f"{page}: {len(chapters)} chapters, {sum(len(chapter.text) for chapter in chapters)} characters")
    if args.output is None:
        return

    api_key = os.environ.pop("OPENAI_API_KEY", "")
    if not api_key:
        parser.error("Set OPENAI_API_KEY to generate the preview")
    if args.compare:
        generate_comparison(args.output, chapters, api_key)
    else:
        with realtime_session(api_key, VOICE) as socket:
            generate_preview(args.site, args.output, soup, chapters, lambda text: synthesize(socket, text))


if __name__ == "__main__":
    main()
