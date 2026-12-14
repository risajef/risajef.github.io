"""Generate and restore the content-addressed Echo narration archive."""

import argparse
import gzip
import json
import os
import random
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .artifact_io import replace_directories
from .openai_tts import MODEL, SAMPLE_RATE, VOICE, IncompleteResponse, realtime_session, split_text, synthesize
from .publish_runtime_assets import upload, write_checksum
from .runtime_assets import sha256
from .site_tts import CACHE, ROOT, chapter_key


LOCK = ROOT / "echo-tts.lock.json"
ARCHIVE = "echo-tts.tar.gz"
MANIFEST = "manifest.json"


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def request_pcm(api_key: str, language: str, text: str) -> bytes:
    from websocket import WebSocketBadStatusException, WebSocketConnectionClosedException, WebSocketTimeoutException

    for attempt in range(6):
        try:
            with realtime_session(api_key, language) as socket:
                return synthesize(socket, text)[0]
        except WebSocketBadStatusException as error:
            if error.status_code not in {429, 500, 502, 503, 504} or "insufficient_quota" in str(error.resp_body):
                raise
            failure = f"HTTP {error.status_code}"
        except IncompleteResponse as error:
            if error.reason == "max_output_tokens" and len(text.split()) > 1:
                words = text.split()
                middle = len(words) // 2
                return request_pcm(api_key, language, " ".join(words[:middle])) + request_pcm(api_key, language, " ".join(words[middle:]))
            if error.status != "failed" or error.code in {"invalid_request_error", "insufficient_quota", "content_filter"}:
                raise
            failure = str(error)
        except RuntimeError as error:
            if "rate_limit" not in str(error) and "closed the connection" not in str(error):
                raise
            failure = str(error)
        except (WebSocketConnectionClosedException, WebSocketTimeoutException, TimeoutError):
            failure = "a Realtime connection interruption"
        if attempt < 5:
            print(f"Retrying a {language} chunk after {failure}", flush=True)
            time.sleep(2 ** (attempt + 2) + random.random())
    raise RuntimeError(f"OpenAI audio failed after six attempts for a {len(text)} character {language} chunk: {failure}")


def encode(parts: list[Path], output: Path) -> dict:
    with tempfile.TemporaryFile() as pcm:
        for part in parts:
            with gzip.open(part, "rb") as handle:
                shutil.copyfileobj(handle, pcm)
        pcm.seek(0)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-i", "pipe:0", "-codec:a", "libmp3lame", "-q:a", "3", str(output),
        ], stdin=pcm, check=True)
    seconds = float(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
        "default=noprint_wrappers=1:nokey=1", str(output),
    ], text=True))
    if seconds <= 0:
        raise ValueError(f"Empty narration {output.name}")
    return {"seconds": seconds, "bytes": output.stat().st_size, "sha256": sha256(output)}


def generate(plan: Path, output: Path, workers: int, checkpoint: Path | None = None) -> None:
    chapters = read_json(plan)
    if not chapters or any(key != chapter_key(clip["language"], clip["text"]) for key, clip in chapters.items()):
        raise ValueError("Invalid or empty Echo chapter plan")
    existing = read_json(CACHE / MANIFEST)["clips"] if (CACHE / MANIFEST).is_file() else {}
    api_key = os.environ.pop("OPENAI_API_KEY", "")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="echo-build-", dir=output.parent) as directory:
        work = Path(directory)
        chunks = checkpoint or work / "chunks"
        chunks.mkdir(parents=True, exist_ok=True)
        assets = work / "assets"
        assets.mkdir()
        clips, requests, chapter_chunks = {}, {}, {}
        for key, chapter in chapters.items():
            name = f"{key}.mp3"
            stored = CACHE / name
            cached = existing.get(key)
            if cached and stored.is_file() and cached["sha256"] == sha256(stored):
                clips[key] = cached
                shutil.copy2(stored, assets / name)
                continue
            language = chapter["language"]
            chunk_keys = []
            for text in split_text(chapter["text"]):
                chunk_key = chapter_key(language, text)
                requests.setdefault(chunk_key, (language, text))
                chunk_keys.append(chunk_key)
            chapter_chunks[key] = chunk_keys
        missing = {key: task for key, task in requests.items() if not (chunks / f"{key}.pcm.gz").is_file()}
        if missing and not api_key:
            raise SystemExit("Set OPENAI_API_KEY to generate missing Echo audio")
        print(f"Echo: {len(clips)} cached chapters, {len(requests) - len(missing)} cached chunks, {len(missing)} new API requests", flush=True)

        def download(item):
            key, (language, text) = item
            target = chunks / f"{key}.pcm.gz"
            temporary = target.with_suffix(".tmp")
            temporary.write_bytes(gzip.compress(request_pcm(api_key, language, text), compresslevel=1, mtime=0))
            temporary.replace(target)

        # Out-of-band requests get independent sessions, including chunks of long chapters.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for index, _ in enumerate(pool.map(download, missing.items()), 1):
                if index % 25 == 0 or index == len(missing):
                    print(f"Echo chunks ready: {index}/{len(missing)}", flush=True)
            def finish(item):
                key, parts = item
                return key, encode([chunks / f"{part}.pcm.gz" for part in parts], assets / f"{key}.mp3")

            clips.update(pool.map(finish, chapter_chunks.items()))

        write_json(assets / MANIFEST, {"model": MODEL, "voice": VOICE, "clips": clips})
        bundle = work / ARCHIVE
        with bundle.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, compresslevel=1) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for file in sorted(assets.iterdir()):
                    info = tarfile.TarInfo(file.name)
                    info.size = file.stat().st_size
                    with file.open("rb") as handle:
                        archive.addfile(info, handle)
        bundle.replace(output)
    print(f"Generated {output} with {len(clips)} Echo chapters", flush=True)


def install(archive: Path, checksum: str) -> None:
    if sha256(archive) != checksum:
        raise ValueError("Echo archive checksum does not match its lock")
    with tempfile.TemporaryDirectory(prefix="echo-restore-") as directory:
        root = Path(directory)
        with tarfile.open(archive, "r:gz") as bundle:
            names = set()
            for member in bundle.getmembers():
                if not member.isfile() or member.name in names or not re.fullmatch(r"manifest\.json|[0-9a-f]{64}\.mp3", member.name):
                    raise ValueError(f"Invalid Echo archive member: {member.name!r}")
                names.add(member.name)
            bundle.extractall(root, filter="data")
        manifest = read_json(root / MANIFEST)
        clips = manifest["clips"]
        if manifest["model"] != MODEL or manifest["voice"] != VOICE or not clips or names != {MANIFEST, *(f"{key}.mp3" for key in clips)}:
            raise ValueError("Echo manifest does not match the archive")
        for key, info in clips.items():
            file = root / f"{key}.mp3"
            if info["seconds"] <= 0 or file.stat().st_size != info["bytes"] or sha256(file) != info["sha256"]:
                raise ValueError(f"Invalid Echo audio: {file.name}")
        replace_directories({CACHE: root})
    print(f"Installed {len(clips)} Echo chapters", flush=True)


def restore() -> None:
    if not LOCK.is_file():
        print("No Echo release selected; valid Piper audio is available as fallback")
        return
    lock = read_json(LOCK)
    checksum = lock["sha256"]
    if lock["version"] != 1 or not re.fullmatch(r"[0-9a-f]{64}", checksum) or lock["release"] != f"echo-tts-sha256-{checksum}":
        raise ValueError("Invalid Echo release lock")
    with tempfile.TemporaryDirectory(prefix="echo-download-") as directory:
        subprocess.run(["gh", "release", "download", lock["release"], "--pattern", ARCHIVE, "--dir", directory], cwd=ROOT, check=True)
        install(Path(directory) / ARCHIVE, checksum)


def publish(archive: Path) -> None:
    if archive.name != ARCHIVE:
        raise ValueError(f"Expected an archive named {ARCHIVE}")
    checksum = sha256(archive)
    if LOCK.is_file() and read_json(LOCK)["sha256"] == checksum:
        print("The current Echo release already contains this archive", flush=True)
        return
    checksum_path = archive.with_suffix(".gz.sha256")
    write_checksum(archive, checksum_path)
    release = upload(archive, checksum_path, prefix="echo-tts")
    temporary = LOCK.with_suffix(".json.tmp")
    write_json(temporary, {"version": 1, "release": release, "sha256": checksum})
    temporary.replace(LOCK)
    print(f"Pinned Echo audio to {release}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generation = commands.add_parser("generate")
    generation.add_argument("plan", type=Path)
    generation.add_argument("output", type=Path)
    generation.add_argument("--workers", type=int, default=10)
    generation.add_argument("--checkpoint", type=Path)
    local = commands.add_parser("install")
    local.add_argument("archive", type=Path)
    local.add_argument("checksum")
    publishing = commands.add_parser("publish")
    publishing.add_argument("archive", type=Path)
    commands.add_parser("restore")
    args = parser.parse_args()
    if args.command == "generate":
        generate(args.plan, args.output, args.workers, args.checkpoint)
    elif args.command == "install":
        install(args.archive, args.checksum)
    elif args.command == "publish":
        publish(args.archive)
    else:
        restore()


if __name__ == "__main__":
    main()
