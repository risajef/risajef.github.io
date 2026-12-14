"""Build the existing MkDocs chapter player with Echo audio and Piper fallback."""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

from .openai_tts import CHUNK_CHARS, MODEL, VOICE, instructions


ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache/echo-tts"
AUDIO = Path("assets/openai-tts/audio")


def chapter_key(language: str, text: str) -> str:
    inputs = (MODEL, VOICE, CHUNK_CHARS, language, instructions(language), text)
    return hashlib.sha256(json.dumps(inputs, ensure_ascii=False).encode()).hexdigest()


def copy_echo(site_dir: Path, paths: set[Path]) -> None:
    for path in sorted(paths):
        output = site_dir / AUDIO / path.name
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, output)


def run(args: list[str]) -> None:
    from mkdocs.__main__ import cli
    from mkdocs_piper_tts.plugin import PiperTTSPlugin

    if os.environ.get("SITE_TTS_PROVIDER") == "piper" or os.environ.get("PIPER_TTS_GENERATE_AUDIO", "").lower() in {"true", "1", "on", "yes"}:
        cli(args, standalone_mode=False)
        return

    os.environ["PIPER_TTS_GENERATE_AUDIO"] = "false"
    chapters = {}
    counts = {"echo": 0, "piper": 0, "pending": 0}
    manifest = CACHE / "manifest.json"
    clips = json.loads(manifest.read_text(encoding="utf-8"))["clips"] if manifest.is_file() else {}
    piper_content = PiperTTSPlugin.on_page_content
    piper_post_build = PiperTTSPlugin.on_post_build
    piper_url = PiperTTSPlugin._audio_rel_path

    def on_page_content(plugin, html, *, page, config, files):
        reading_time = plugin.config["insert_reading_time_after_heading"]
        plugin.config["insert_reading_time_after_heading"] = False
        try:
            html = piper_content(plugin, html, page=page, config=config, files=files)
        finally:
            plugin.config["insert_reading_time_after_heading"] = reading_time
        source = page.file.src_path
        playlist = plugin._playlist_by_page.get(source)
        if not playlist:
            return html

        language = page.meta["lang"].lower().split("-", 1)[0]
        sections = plugin._extract_sections(html, fallback_title=str(page.title or "Page"))
        selected = []
        for section, track in zip(sections, playlist, strict=True):
            text = section["text"]
            key = chapter_key(language, text)
            chapters.setdefault(key, {"language": language, "text": text})
            piper_stale = plugin._pending_audio.pop(track["audio_path"], None) is not None
            echo_path = CACHE / f"{key}.mp3"
            if key in clips and echo_path.is_file() and echo_path.stat().st_size == clips[key]["bytes"]:
                track["audio_path"] = echo_path
                track["duration_seconds"] = clips[key]["seconds"]
                counts["echo"] += 1
                selected.append(track)
            elif not piper_stale:
                counts["piper"] += 1
                selected.append(track)
            else:
                counts["pending"] += 1
        plugin._playlist_by_page[source] = selected
        plugin._audio_by_page[source] = selected[0]["audio_path"] if selected else None
        if reading_time:
            html = plugin._insert_after_first_heading(html, str(plugin.render_reading_time(page)))
        return html

    def audio_url(plugin, path):
        if path.parent == CACHE:
            return (AUDIO / path.name).as_posix()
        return piper_url(plugin, path)

    def on_post_build(plugin, config):
        playlists = plugin._playlist_by_page
        paths = {track["audio_path"] for tracks in playlists.values() for track in tracks}
        echo_paths = {path for path in paths if path.parent == CACHE}
        try:
            plugin._playlist_by_page = {
                page: [track for track in tracks if track["audio_path"] not in echo_paths]
                for page, tracks in playlists.items()
            }
            piper_post_build(plugin, config)
        finally:
            plugin._playlist_by_page = playlists
        copy_echo(Path(config.site_dir), echo_paths)

    with patch.object(PiperTTSPlugin, "on_page_content", on_page_content), \
         patch.object(PiperTTSPlugin, "on_post_build", on_post_build), \
         patch.object(PiperTTSPlugin, "_audio_rel_path", audio_url):
        cli(args, standalone_mode=False)

    plan = os.environ.get("ECHO_TTS_PLAN")
    if plan:
        Path(plan).write_text(json.dumps(chapters, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    print(f"Narration: {counts['echo']} Echo, {counts['piper']} Piper fallback, {counts['pending']} pending; {len(chapters)} unique chapters")
    if os.environ.get("REQUIRE_ECHO_TTS") == "true" and (not counts["echo"] or counts["piper"] or counts["pending"]):
        raise SystemExit("The refreshed Echo archive does not cover every chapter in this revision")


if __name__ == "__main__":
    run(sys.argv[1:])
